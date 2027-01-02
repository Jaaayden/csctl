"""Event-driven 0-token watchers for CryoSPARC jobs and data copy directories."""

from __future__ import annotations

import json
import re
import signal
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from csctl.awake import keep_awake
from csctl.client import connect_cryosparc, pick_ssh_lane, ssh_run
from csctl.config import CsctlConfig, MicroscopePreset
from csctl.i18n import resolve_lang, t
from csctl.notify import send_notification
from csctl.state import ProjectStateStore

_TERMINAL_BAD = {"failed", "killed"}
_ACTIVE_STATES = {"building", "queued", "launched", "started", "running"}

_PROGRESS_PATTERNS = [
    re.compile(r"\]\s*(\d+)\s*/\s*(\d+)\s*\(\d+%\)"),
    re.compile(r"(?:Processed|Completed|Extracted|Aligned|Estimated|Denoised|Picked)\s+(\d+)\s+(?:of|/)\s+(\d+)", re.I),
    re.compile(r"\[(\d+)\s*/\s*(\d+)\]"),
    re.compile(r"Iteration\s+(\d+)\s*(?:of|/)\s*(\d+)", re.I),
    re.compile(r"Done\s+iteration\s+(\d+)", re.I),
    re.compile(r"GSFSC\s+Resolution[:\s]+([0-9.]+\s*A)", re.I),
]
_MICS_RANGE_PAT = re.compile(r"Processing\s+mics\s+(\d+)\s+to\s+(\d+)", re.I)
_MICS_TOTAL_PAT = re.compile(r"Loaded\s+info\s+for\s+([\d,]+)\s+micrographs", re.I)


def serialize_error_list(items: Any) -> list[Any]:
    """Convert CryoSPARC RunError / model objects into JSON-serializable values."""
    out: list[Any] = []
    for item in items or []:
        if isinstance(item, (str, int, float, bool)) or item is None:
            out.append(item)
        elif hasattr(item, "model_dump"):
            out.append(item.model_dump(mode="json"))
        elif isinstance(item, dict):
            out.append({str(k): v for k, v in item.items()})
        elif hasattr(item, "message"):
            entry: dict[str, Any] = {"message": str(getattr(item, "message", ""))}
            if hasattr(item, "warning"):
                entry["warning"] = bool(getattr(item, "warning", False))
            out.append(entry)
        else:
            out.append(str(item))
    return out


def parse_progress_from_logs(texts: list[str]) -> tuple[int | None, int | None, str]:
    """Extract (done, total, summary) from recent CryoSPARC event log lines."""
    done: int | None = None
    total: int | None = None
    summary = ""
    for line in reversed(texts):
        s = line.strip()
        if not s:
            continue
        if not summary:
            summary = s[:120]
        for pat in _PROGRESS_PATTERNS[:4]:
            m = pat.search(s)
            if m:
                try:
                    return int(m.group(1)), int(m.group(2)), s[:120]
                except ValueError:
                    pass
        m_iter = _PROGRESS_PATTERNS[4].search(s)
        if m_iter and done is None:
            try:
                done = int(m_iter.group(1))
                summary = s[:120]
            except ValueError:
                pass
        m_mics = _MICS_RANGE_PAT.search(s)
        if m_mics and done is None:
            try:
                done = int(m_mics.group(1))
                summary = s[:120]
            except ValueError:
                pass
    return done, total, summary


def format_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "?"
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    h = s // 3600
    m = (s % 3600) // 60
    return f"{h}h{m:02d}m"


def _iso(dt: Any) -> str:
    if dt is None:
        return ""
    if isinstance(dt, datetime):
        return dt.isoformat()
    return str(dt)


def extract_job_progress(cs: Any, project_uid: str, job: Any, *, fetch_tail: bool = True) -> dict[str, Any]:
    """Refresh job metadata and fetch incremental tail logs (checkpoint=-1) quickly."""
    job.refresh()
    m = job.model
    outs: dict[str, int] = {}
    try:
        for k, v in m.spec.outputs.root.items():
            ni = getattr(v, "num_items", None)
            if ni is not None:
                outs[k] = int(ni)
    except Exception:
        pass

    tail_lines: list[str] = []
    progress_lines: list[tuple[str, str]] = []
    inferred_total: int | None = None
    last_ev_ts = ""
    if fetch_tail:
        try:
            events = list(cs.api.jobs.get_event_logs(project_uid, job.uid))
            latest_ts = ""
            for ev in events:
                txt = getattr(ev, "text", None)
                clean = str(txt).strip().replace("\n", " | ") if txt else ""
                ts_raw = getattr(ev, "updated_at", None) or getattr(ev, "created_at", None)
                ts_iso = _iso(ts_raw)
                if ts_iso and ts_iso >= latest_ts:
                    latest_ts = ts_iso
                if clean:
                    if inferred_total is None:
                        mt = _MICS_TOTAL_PAT.search(clean)
                        if mt:
                            try:
                                inferred_total = int(mt.group(1).replace(",", ""))
                            except ValueError:
                                pass
                    if any(p.search(clean) for p in _PROGRESS_PATTERNS[:5]) or _MICS_RANGE_PAT.search(clean):
                        progress_lines.append((ts_iso, clean))
            for ev in events[-20:]:
                txt = getattr(ev, "text", None)
                if txt:
                    tail_lines.append(str(txt).strip().replace("\n", " | "))
            last_ev_ts = latest_ts
        except Exception:
            pass

    done, total, last_msg = parse_progress_from_logs(tail_lines)
    if done is None and progress_lines:
        # CryoSPARC updates progress bars in-place on earlier events (e.g. RBMC).
        # Pick the most recently updated progress event (tie-break by event order).
        best_idx = max(
            range(len(progress_lines)),
            key=lambda i: (progress_lines[i][0], i),
        )
        p_done, p_total, p_msg = parse_progress_from_logs([progress_lines[best_idx][1]])
        if p_done is not None:
            done, total, last_msg = p_done, p_total, p_msg
    if done is not None and total is None and inferred_total is not None:
        total = inferred_total
        if done > total:
            done = total
    completed_count = getattr(m, "completed_count", None)
    if done is None and isinstance(completed_count, int) and completed_count > 0:
        done = completed_count

    duration_s: float | None = None
    started_at = getattr(m, "started_at", None)
    completed_at = getattr(m, "completed_at", None)
    if isinstance(started_at, datetime) and isinstance(completed_at, datetime):
        duration_s = (completed_at - started_at).total_seconds()
    elif isinstance(started_at, datetime):
        now = datetime.now(timezone.utc)
        st_utc = started_at if started_at.tzinfo else started_at.replace(tzinfo=timezone.utc)
        duration_s = (now - st_utc).total_seconds()

    queue_status = getattr(m, "queue_status", None)
    queue_message = getattr(m, "queue_message", None)
    requested_gpus: int | None = None
    try:
        params_obj = getattr(getattr(m, "spec", None), "params", None)
        params_dict = params_obj.model_dump() if hasattr(params_obj, "model_dump") else (params_obj if isinstance(params_obj, dict) else {})
        raw_g = params_dict.get("compute_num_gpus")
        if raw_g is not None:
            requested_gpus = int(raw_g)
    except Exception:
        pass
    if not last_msg and job.status == "queued" and queue_message:
        last_msg = str(queue_message).strip()[:120]

    return {
        "job": job.uid,
        "type": job.type,
        "title": getattr(m, "title", "") or "",
        "status": job.status,
        "lane": getattr(m, "queued_to_lane", None),
        "queue_status": str(queue_status) if queue_status is not None else None,
        "queue_message": str(queue_message) if queue_message is not None else None,
        "requested_gpus": requested_gpus,
        "started_at": _iso(started_at),
        "completed_at": _iso(completed_at),
        "duration_s": round(duration_s, 1) if duration_s is not None else None,
        "completed_count": completed_count,
        "progress_raw": getattr(m, "progress", None),
        "done": done,
        "total": total,
        "last_event_ts": last_ev_ts,
        "last_msg": last_msg,
        "tail_lines": tail_lines[-8:],
        "outputs": outs,
        "errors_run": serialize_error_list(getattr(m, "errors_run", None)),
        "build_errors": serialize_error_list(getattr(m, "build_errors", None)),
    }


def _is_resource_queued(info: dict[str, Any]) -> bool:
    """Return True when a queued job has ready inputs but is waiting for GPUs/resources."""
    if info.get("status") != "queued":
        return False
    qs = str(info.get("queue_status") or "").strip().lower()
    qm = str(info.get("queue_message") or "").strip().lower()
    if qs == "waiting_inputs" or "inputs are not ready" in qm or "waiting because inputs" in qm:
        return False
    if any(tok in qs for tok in ("resource", "gpu", "license", "slot")):
        return True
    if any(tok in qm for tok in ("resources needed", "waiting for", "gpu", "not enough", "insufficient")):
        return True
    return False


def _progress_fingerprint(info: dict[str, Any]) -> tuple[Any, ...]:
    return (
        info.get("completed_count"),
        info.get("done"),
        info.get("total"),
        str(info.get("progress_raw")),
        info.get("last_event_ts"),
        info.get("last_msg"),
    )


def _estimate_eta(samples: list[tuple[float, int]], total: int | None) -> tuple[float | None, float | None]:
    """Return (rate_per_sec, eta_sec) from timestamped (wall_ts, done) samples."""
    if not total or len(samples) < 2:
        return None, None
    t0, d0 = samples[0]
    t1, d1 = samples[-1]
    dt = t1 - t0
    dd = d1 - d0
    if dt < 5 or dd <= 0:
        return None, None
    rate = dd / dt
    rem = max(0, total - d1)
    return rate, rem / rate


def _format_job_brief(info: dict[str, Any], *, include_type: bool = False) -> str:
    """Format one watched job concisely for live single-line progress output."""
    lane = f"@{info['lane']}" if info.get("lane") else ""
    head = f"{info['job']}{lane}"
    if include_type and info.get("type"):
        head += f" {info['type']}"
    st = str(info.get("status") or "")
    if st in ("running", "launched", "started"):
        metrics: list[str] = []
        if info.get("done") is not None and info.get("total"):
            pct = info["done"] / info["total"] * 100
            prog = f"{info['done']}/{info['total']}({pct:.1f}%)"
        elif info.get("done") is not None:
            prog = f"iter={info['done']}"
        else:
            prog = st
        if info.get("rate_per_s"):
            metrics.append(f"{info['rate_per_s']:.2f}/s")
        if info.get("eta_s") is not None:
            metrics.append(f"ETA {format_duration(info.get('eta_s'))}")
        if metrics:
            return f"{head} {prog}[{', '.join(metrics)}]"
        return f"{head} {prog}"
    if st == "queued":
        qtag = info.get("queue_status") or ("waiting_resources" if _is_resource_queued(info) else "")
        return f"{head} queued({qtag})" if qtag else f"{head} queued"
    return f"{head} {st}"


def _format_watch_line(title_prefix: str, infos: list[dict[str, Any]], now_str: str | None = None) -> str:
    """Render a multi-job status summary line showing done/run/queued counts and all active jobs."""
    ts = now_str or datetime.now().strftime("%H:%M:%S")
    total = len(infos)
    done_cnt = sum(1 for i in infos if i["status"] == "completed")
    active = [i for i in infos if i["status"] in ("running", "launched", "started")]
    waiting = [i for i in infos if i["status"] == "waiting"]
    queued = [i for i in infos if i["status"] == "queued"]
    q_res = [i for i in queued if _is_resource_queued(i)]

    parts = [f"done={done_cnt}/{total}", f"run={len(active)}"]
    if waiting:
        parts.append(f"wait={len(waiting)}")
    if q_res:
        parts.append(f"q={len(queued)}(res={len(q_res)})")
    else:
        parts.append(f"q={len(queued)}")

    if active:
        include_type = len(active) == 1
        shown = [_format_job_brief(i, include_type=include_type) for i in active[:4]]
        if len(active) > 4:
            shown.append(f"+{len(active) - 4} more")
        detail = " ; ".join(shown)
    elif q_res:
        shown = [_format_job_brief(i, include_type=(len(q_res) == 1)) for i in q_res[:3]]
        if len(q_res) > 3:
            shown.append(f"+{len(q_res) - 3} more")
        detail = " ; ".join(shown)
    else:
        focus = next((i for i in infos if i["status"] != "completed"), infos[-1])
        detail = _format_job_brief(focus, include_type=True)

    return f"[{ts}] {title_prefix} {' '.join(parts)} | {detail}"


def _format_heartbeat_body(infos: list[dict[str, Any]], lang: str) -> str:
    """Format periodic heartbeat notification body from the current job snapshots."""
    active_summary = [i for i in infos if i["status"] in ("running", "launched", "started")]
    focus = active_summary[0] if active_summary else next((i for i in infos if i["status"] != "completed"), infos[-1])
    done_cnt = sum(1 for i in infos if i["status"] == "completed")
    prog_str = ""
    if focus.get("done") is not None and focus.get("total"):
        pct = focus["done"] / focus["total"] * 100
        prog_str = f" {focus['done']}/{focus['total']} ({pct:.1f}%)"
    elif focus.get("done") is not None:
        prog_str = f" iter/cnt={focus['done']}"
    eta_str = f" | ETA {format_duration(focus.get('eta_s'))}" if focus.get("eta_s") is not None else ""
    return t(
        lang,
        "watch_hb_body",
        done=done_cnt,
        total=len(infos),
        job=focus["job"],
        job_type=focus["type"],
        status=focus["status"],
        prog=prog_str,
        eta=eta_str,
    )


def _render_status_md(project_uid: str, workspace_uid: str | None, rows: list[dict[str, Any]], note: str = "") -> str:
    now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    header = f"# {project_uid}" + (f"-{workspace_uid}" if workspace_uid else "") + " Status\n\n"
    header += f"- Updated: `{now_s}`\n"
    if note:
        header += f"- Note: {note}\n"
    header += "\n| Job | Type | Status | Lane | Progress | Duration | ETA | Last Event |\n"
    header += "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
    for r in rows:
        prog = "-"
        if r.get("done") is not None and r.get("total"):
            pct = r["done"] / r["total"] * 100
            prog = f"{r['done']}/{r['total']} ({pct:.1f}%)"
        elif r.get("done") is not None:
            prog = str(r["done"])
        eta_s = format_duration(r.get("eta_s")) if r.get("eta_s") is not None else "-"
        dur_s = format_duration(r.get("duration_s"))
        msg = str(r.get("last_msg") or "").replace("|", "/")[:60]
        header += (
            f"| `{r['job']}` | `{r['type']}` | **{r['status']}** | {r.get('lane') or '-'} "
            f"| {prog} | {dur_s} | {eta_s} | {msg} |\n"
        )
    return header


def _output_result(payload: dict[str, Any], as_json: bool = True) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, default=str), flush=True)
    else:
        print(f"RESULT: {payload.get('reason')} | {json.dumps(payload, ensure_ascii=False, default=str)}", flush=True)


def _net_retry_delay(consec_errors: int, interval: int, unlimited: bool) -> float:
    """Compute retry delay (seconds) after consecutive network/API errors."""
    if not unlimited:
        return float(min(interval, 30))
    base = max(5, min(interval, 15))
    cap = max(interval, 60)
    return float(min(cap, base * (2 ** max(0, consec_errors - 1))))


def _interruptible_sleep(
    seconds: float,
    is_stopped: Any,
    *,
    deadline: float | None = None,
) -> None:
    """Sleep up to `seconds` while checking `is_stopped()` and an optional monotonic `deadline`."""
    end = time.monotonic() + max(0.0, seconds)
    if deadline is not None:
        end = min(end, deadline)
    while not is_stopped():
        rem = end - time.monotonic()
        if rem <= 0:
            break
        time.sleep(min(1.0, rem))


def run_watch(
    cfg: CsctlConfig,
    project_uid: str,
    job_uids: list[str],
    *,
    workspace_uid: str | None = None,
    manual_jobs: set[str] | None = None,
    poll_interval: int | None = None,
    stall_minutes: int | None = None,
    queue_stall_minutes: int | None = None,
    max_net_errors: int | None = None,
    max_wait_sec: int = 0,
    heartbeat_sec: int | None = None,
    bark_progress: bool | None = None,
    bark_done: bool = True,
    bark_on_fail: bool | None = None,
    bark_on_disconnect: bool | None = None,
    no_awake: bool = False,
    status_md_path: Path | None = None,
    lang: str | None = None,
) -> int:
    """Watch CryoSPARC jobs with 0-token polling, stall detection, and idempotent notifications."""
    project_uid = project_uid.upper()
    watched = [j.upper() for j in job_uids]
    manual = {j.upper() for j in (manual_jobs or set())}
    eff_lang = resolve_lang(lang, cfg.ui.lang)
    interval = max(5, int(poll_interval if poll_interval is not None else cfg.watch.poll_interval_sec))
    stall_sec = max(60, int((stall_minutes if stall_minutes is not None else cfg.watch.stall_minutes) * 60))
    raw_q_min = cfg.watch.queue_stall_minutes if queue_stall_minutes is None else int(queue_stall_minutes)
    queue_stall_sec = max(0, raw_q_min * 60)
    hb_sec = int(heartbeat_sec if heartbeat_sec is not None else cfg.watch.heartbeat_sec)
    do_bark_progress = cfg.watch.bark_on_intermediate_complete if bark_progress is None else bark_progress
    do_bark_fail = cfg.watch.bark_on_fail if bark_on_fail is None else bark_on_fail
    do_bark_disc = cfg.watch.bark_on_disconnect if bark_on_disconnect is None else bark_on_disconnect
    raw_max_net = cfg.watch.max_net_errors if max_net_errors is None else int(max_net_errors)
    unlimited_net_retry = raw_max_net <= 0
    max_net_err = 0 if unlimited_net_retry else raw_max_net

    store = ProjectStateStore(project_uid)
    stop_requested = False

    def _handle_stop(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    old_sigint = signal.signal(signal.SIGINT, _handle_stop)
    old_sigterm = signal.signal(signal.SIGTERM, _handle_stop)

    title_prefix = f"{project_uid}-{workspace_uid}" if workspace_uid else project_uid
    start_wall = time.monotonic()
    deadline_wall = (start_wall + max_wait_sec) if max_wait_sec > 0 else None
    last_hb = start_wall
    consec_errors = 0
    disconnect_started: float | None = None

    last_fp: dict[str, tuple[Any, ...]] = {}
    last_change: dict[str, float] = {}
    queue_wait_start: dict[str, float] = {}
    samples: dict[str, list[tuple[float, int]]] = {}
    last_status: dict[str, str] = {}

    try:
        with keep_awake(not no_awake, reason=f"csctl watch {title_prefix}"):
            while not stop_requested:
                now_wall = time.monotonic()
                try:
                    cs = connect_cryosparc(cfg.instance, timeout=cfg.instance.timeout)
                    proj = cs.find_project(project_uid)
                    infos: list[dict[str, Any]] = []
                    for juid in watched:
                        job = proj.find_job(juid)
                        info = extract_job_progress(cs, project_uid, job, fetch_tail=True)
                        # Track rate / ETA
                        if info.get("done") is not None and info.get("total"):
                            buf = samples.setdefault(juid, [])
                            if not buf or buf[-1][1] != info["done"]:
                                buf.append((now_wall, int(info["done"])))
                                if len(buf) > 12:
                                    buf.pop(0)
                            rate, eta_s = _estimate_eta(buf, info["total"])
                            info["rate_per_s"] = round(rate, 4) if rate is not None else None
                            info["eta_s"] = round(eta_s, 1) if eta_s is not None else None
                        infos.append(info)
                        store.update_job_snapshot(juid, {k: v for k, v in info.items() if k != "tail_lines"})
                    if consec_errors > 0:
                        outage_s = max(0.0, now_wall - (disconnect_started or now_wall))
                        for k in list(last_change.keys()):
                            last_change[k] += outage_s
                        for k in list(queue_wait_start.keys()):
                            queue_wait_start[k] += outage_s
                        print(
                            f"[{datetime.now().strftime('%H:%M:%S')}] {title_prefix} reconnected "
                            f"after {consec_errors} errors ({format_duration(outage_s)})",
                            flush=True,
                        )
                    consec_errors = 0
                    disconnect_started = None
                except Exception as exc:
                    consec_errors += 1
                    if disconnect_started is None:
                        disconnect_started = now_wall
                    retry_s = _net_retry_delay(consec_errors, interval, unlimited_net_retry)
                    err_limit_str = f"{consec_errors}/inf, retry in {int(retry_s)}s" if unlimited_net_retry else f"{consec_errors}/{max_net_err}"
                    print(
                        f"[{datetime.now().strftime('%H:%M:%S')}] {title_prefix} API error "
                        f"({err_limit_str}): {exc}",
                        flush=True,
                    )
                    if not unlimited_net_retry and consec_errors >= max_net_err:
                        if do_bark_disc:
                            send_notification(
                                cfg.notify,
                                t(eff_lang, "watch_unreachable_title", prefix=title_prefix),
                                t(eff_lang, "watch_unreachable_body", errors=consec_errors, err=str(exc)[:180]),
                            )
                        _output_result(
                            {
                                "reason": "unreachable",
                                "project": project_uid,
                                "workspace": workspace_uid,
                                "jobs": watched,
                                "consecutive_errors": consec_errors,
                                "error": str(exc)[:300],
                            }
                        )
                        return 4
                    if max_wait_sec > 0 and (time.monotonic() - start_wall >= max_wait_sec):
                        _output_result(
                            {
                                "reason": "max_wait_reached",
                                "project": project_uid,
                                "workspace": workspace_uid,
                                "elapsed_s": round(time.monotonic() - start_wall, 1),
                                "consecutive_errors": consec_errors,
                                "error": str(exc)[:300],
                                "jobs": watched,
                            }
                        )
                        return 5
                    _interruptible_sleep(retry_s, lambda: stop_requested, deadline=deadline_wall)
                    continue

                # Check terminal failures first (wake Agent for self-healing; Bark only if requested)
                for info in infos:
                    juid = info["job"]
                    st = info["status"]
                    if st in _TERMINAL_BAD:
                        if do_bark_fail and not store.is_notified(juid, st):
                            send_notification(
                                cfg.notify,
                                t(eff_lang, "watch_failed_title", prefix=title_prefix, job=juid, status=st),
                                t(
                                    eff_lang,
                                    "watch_failed_body",
                                    job_type=info["type"],
                                    status=st,
                                    msg=info.get("last_msg", "")[:160],
                                ),
                            )
                            store.mark_notified(juid, st, info["type"])
                        store.save()
                        store.write_status_md(
                            _render_status_md(project_uid, workspace_uid, infos, note=f"{juid} {st}"),
                            status_md_path,
                        )
                        _output_result(
                            {
                                "reason": "job_failed",
                                "project": project_uid,
                                "workspace": workspace_uid,
                                "job": info,
                            }
                        )
                        return 2

                # Check intermediate completions (idempotent Bark)
                all_done = all(info["status"] == "completed" for info in infos)
                for idx, info in enumerate(infos):
                    juid = info["job"]
                    st = info["status"]
                    prev_st = last_status.get(juid)
                    last_status[juid] = st

                    if st == "completed" and not all_done and do_bark_progress:
                        if not store.is_notified(juid, "completed"):
                            nxt = next((x["job"] + " " + x["type"] for x in infos[idx + 1 :] if x["status"] != "completed"), "")
                            outs_s = ", ".join(f"{k}={v}" for k, v in info.get("outputs", {}).items() if v)
                            body = t(
                                eff_lang,
                                "watch_done_body",
                                job_type=info["type"],
                                duration=format_duration(info.get("duration_s")),
                            )
                            if outs_s:
                                body += t(eff_lang, "watch_done_outputs", outputs=outs_s)
                            if nxt:
                                body += t(eff_lang, "watch_done_next", next_job=nxt)
                            send_notification(
                                cfg.notify,
                                t(eff_lang, "watch_done_title", prefix=title_prefix, job=juid),
                                body,
                            )
                            store.mark_notified(juid, "completed", info["type"])

                    # Detect waiting interactive job
                    if st == "waiting":
                        is_manual = juid in manual
                        if is_manual and not store.is_notified(juid, "waiting"):
                            send_notification(
                                cfg.notify,
                                t(eff_lang, "watch_manual_title", prefix=title_prefix, job=juid),
                                t(eff_lang, "watch_manual_body", job_type=info["type"]),
                            )
                            store.mark_notified(juid, "waiting", "manual")
                        store.save()
                        store.write_status_md(
                            _render_status_md(project_uid, workspace_uid, infos, note=f"{juid} waiting"),
                            status_md_path,
                        )
                        _output_result(
                            {
                                "reason": "waiting",
                                "manual": is_manual,
                                "project": project_uid,
                                "workspace": workspace_uid,
                                "job": info,
                            }
                        )
                        return 0

                    # Stall detection ONLY while actively running (never cuts off progressing 24h+ jobs!)
                    if st == "running":
                        fp = _progress_fingerprint(info)
                        if prev_st != "running" or juid not in last_fp or last_fp[juid] != fp:
                            last_fp[juid] = fp
                            last_change[juid] = now_wall
                        elif now_wall - last_change[juid] >= stall_sec:
                            stalled_min = round((now_wall - last_change[juid]) / 60.0, 1)
                            store.save()
                            store.write_status_md(
                                _render_status_md(
                                    project_uid, workspace_uid, infos, note=f"{juid} stalled {stalled_min}m"
                                ),
                                status_md_path,
                            )
                            _output_result(
                                {
                                    "reason": "stalled",
                                    "project": project_uid,
                                    "workspace": workspace_uid,
                                    "stall_minutes": stalled_min,
                                    "job": info,
                                }
                            )
                            return 3
                    else:
                        last_change.pop(juid, None)
                        last_fp.pop(juid, None)

                    # Resource-starvation detection for queued jobs whose inputs are ready
                    if _is_resource_queued(info):
                        if juid not in queue_wait_start:
                            queue_wait_start[juid] = now_wall
                        elif queue_stall_sec > 0 and (now_wall - queue_wait_start[juid]) >= queue_stall_sec:
                            waited_min = round((now_wall - queue_wait_start[juid]) / 60.0, 1)
                            store.save()
                            store.write_status_md(
                                _render_status_md(
                                    project_uid,
                                    workspace_uid,
                                    infos,
                                    note=f"{juid} queued_resources {waited_min}m",
                                ),
                                status_md_path,
                            )
                            _output_result(
                                {
                                    "reason": "queued_resources",
                                    "project": project_uid,
                                    "workspace": workspace_uid,
                                    "queued_minutes": waited_min,
                                    "job": info,
                                }
                            )
                            return 3
                    else:
                        queue_wait_start.pop(juid, None)

                # Print concise live status line & update status markdown board
                store.save()
                store.write_status_md(_render_status_md(project_uid, workspace_uid, infos), status_md_path)
                print(_format_watch_line(title_prefix, infos), flush=True)

                # All completed!
                if all_done:
                    if bark_done:
                        last_j = infos[-1]
                        if not store.is_notified(last_j["job"], "completed"):
                            names = ", ".join(f"{i['job']}({format_duration(i.get('duration_s'))})" for i in infos)
                            send_notification(
                                cfg.notify,
                                t(eff_lang, "watch_all_done_title", prefix=title_prefix, count=len(infos)),
                                t(eff_lang, "watch_all_done_body", names=names),
                            )
                            store.mark_notified(last_j["job"], "completed", "batch_done")
                            store.save()
                    _output_result(
                        {
                            "reason": "all_completed",
                            "project": project_uid,
                            "workspace": workspace_uid,
                            "jobs": [
                                {
                                    "job": i["job"],
                                    "type": i["type"],
                                    "status": i["status"],
                                    "duration_s": i["duration_s"],
                                    "outputs": i["outputs"],
                                }
                                for i in infos
                            ],
                        }
                    )
                    return 0

                # Optional periodic Bark heartbeat for very long jobs (0 tokens)
                if hb_sec > 0 and (now_wall - last_hb >= hb_sec):
                    hb_body = _format_heartbeat_body(infos, eff_lang)
                    send_notification(
                        cfg.notify,
                        t(eff_lang, "watch_hb_title", prefix=title_prefix),
                        hb_body,
                    )
                    last_hb = now_wall

                # Optional bounded max wait (useful for Codex)
                if max_wait_sec > 0 and (now_wall - start_wall >= max_wait_sec):
                    _output_result(
                        {
                            "reason": "max_wait_reached",
                            "project": project_uid,
                            "workspace": workspace_uid,
                            "elapsed_s": round(now_wall - start_wall, 1),
                            "jobs": [
                                {
                                    "job": i["job"],
                                    "type": i["type"],
                                    "status": i["status"],
                                    "done": i["done"],
                                    "total": i["total"],
                                    "eta_s": i.get("eta_s"),
                                }
                                for i in infos
                            ],
                        }
                    )
                    return 5

                # Interruptible sleep
                _interruptible_sleep(interval, lambda: stop_requested, deadline=deadline_wall)
    finally:
        signal.signal(signal.SIGINT, old_sigint)
        signal.signal(signal.SIGTERM, old_sigterm)

    _output_result({"reason": "stopped", "project": project_uid, "workspace": workspace_uid, "jobs": watched})
    return 130


@dataclass
class CopySnapshot:
    count: int
    total_bytes: int
    max_mtime: float
    open_writers: int


def evaluate_copy_state(
    snap: CopySnapshot,
    *,
    expected: int,
    unchanged_sec: float,
    near_ratio: float = 0.95,
    stable_exact_sec: float = 60.0,
    stable_near_sec: float = 120.0,
    stall_sec: float = 600.0,
) -> str:
    """Pure decision logic for NFS clock-skew-immune copy monitoring.

    Returns: 'completed_exact' | 'completed_near' | 'stalled' | 'in_progress'
    """
    if snap.open_writers > 0:
        return "in_progress"
    if expected > 0 and snap.count >= expected and unchanged_sec >= stable_exact_sec:
        return "completed_exact"
    if expected > 0 and snap.count >= expected * near_ratio and unchanged_sec >= stable_near_sec:
        return "completed_near"
    if snap.count < max(1, expected * near_ratio) and unchanged_sec >= stall_sec:
        return "stalled"
    return "in_progress"


def _remote_copy_snapshot(
    ssh_host: str,
    target_dir: str,
    extensions: list[str],
    exclude_patterns: list[str],
) -> CopySnapshot:
    """Take a snapshot of movie files over SSH without relying on local clock vs NFS mtime."""
    script = f"""
import fnmatch, json, os, subprocess
root = {target_dir!r}
exts = tuple({[e.lower() for e in extensions]!r})
excludes = {[p.lower() for p in exclude_patterns]!r}
count = 0
total_bytes = 0
max_mtime = 0.0
if os.path.isdir(root):
    for dp, _, fns in os.walk(root):
        for fn in fns:
            low = fn.lower()
            if not low.endswith(exts):
                continue
            if any(fnmatch.fnmatch(low, pat) for pat in excludes):
                continue
            fp = os.path.join(dp, fn)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            count += 1
            total_bytes += st.st_size
            if st.st_mtime > max_mtime:
                max_mtime = st.st_mtime
open_writers = 0
try:
    out = subprocess.run(["lsof", "+D", root], capture_output=True, text=True, timeout=10)
    if out.returncode == 0:
        for line in out.stdout.splitlines()[1:]:
            cols = line.split()
            if len(cols) >= 4 and any(ch in cols[3] for ch in ("w", "u")):
                open_writers += 1
except Exception:
    pass
print(json.dumps({{"count": count, "total_bytes": total_bytes, "max_mtime": max_mtime, "open_writers": open_writers}}))
"""
    res = ssh_run(ssh_host, "python3 -", timeout=35, stdin_text=script)
    if res.returncode != 0:
        raise RuntimeError(f"SSH copy snapshot failed: {(res.stderr or res.stdout).strip()[:200]}")
    data = json.loads(res.stdout.strip().splitlines()[-1])
    return CopySnapshot(
        count=int(data["count"]),
        total_bytes=int(data["total_bytes"]),
        max_mtime=float(data["max_mtime"]),
        open_writers=int(data["open_writers"]),
    )


def run_watch_copy(
    cfg: CsctlConfig,
    target_dir: str,
    expected: int,
    *,
    microscope: str = "default",
    ssh_lane: str | None = None,
    poll_interval: int = 30,
    stable_exact_sec: int = 60,
    stable_near_sec: int = 120,
    stall_minutes: int | None = None,
    max_net_errors: int | None = None,
    max_wait_sec: int = 0,
    bark_done: bool = True,
    bark_on_stall: bool = True,
    no_awake: bool = False,
    lang: str | None = None,
) -> int:
    """Watch a remote directory until movie copy finishes or stalls (NFS clock-skew immune)."""
    preset: MicroscopePreset = cfg.get_microscope(microscope)
    lane = pick_ssh_lane(cfg.enabled_lanes() or cfg.lanes, data_path=target_dir, preferred=ssh_lane)
    stall_sec = max(60, int((stall_minutes if stall_minutes is not None else cfg.watch.copy_stall_minutes) * 60))
    interval = max(10, int(poll_interval))
    eff_lang = resolve_lang(lang, cfg.ui.lang)
    raw_max_net = cfg.watch.max_net_errors if max_net_errors is None else int(max_net_errors)
    unlimited_net_retry = raw_max_net <= 0
    max_net_err = 0 if unlimited_net_retry else raw_max_net

    stop_requested = False

    def _handle_stop(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    old_sigint = signal.signal(signal.SIGINT, _handle_stop)
    old_sigterm = signal.signal(signal.SIGTERM, _handle_stop)

    prev_sig: tuple[int, int, float] | None = None
    last_change_wall = time.monotonic()
    start_wall = last_change_wall
    deadline_wall = (start_wall + max_wait_sec) if max_wait_sec > 0 else None
    samples: list[tuple[float, int]] = []
    consec_errors = 0
    disconnect_started: float | None = None

    try:
        with keep_awake(not no_awake, reason=f"csctl watch-copy {Path(target_dir).name}"):
            while not stop_requested:
                now_wall = time.monotonic()
                try:
                    snap = _remote_copy_snapshot(
                        lane.ssh_host, target_dir, preset.extensions, preset.exclude_patterns
                    )
                    if consec_errors > 0:
                        outage_s = max(0.0, now_wall - (disconnect_started or now_wall))
                        last_change_wall += outage_s
                        print(
                            f"[{datetime.now().strftime('%H:%M:%S')}] watch-copy {Path(target_dir).name} "
                            f"reconnected after {consec_errors} errors ({format_duration(outage_s)})",
                            flush=True,
                        )
                    consec_errors = 0
                    disconnect_started = None
                except Exception as exc:
                    consec_errors += 1
                    if disconnect_started is None:
                        disconnect_started = now_wall
                    retry_s = _net_retry_delay(consec_errors, interval, unlimited_net_retry)
                    err_limit_str = f"{consec_errors}/inf, retry in {int(retry_s)}s" if unlimited_net_retry else f"{consec_errors}/{max_net_err}"
                    print(
                        f"[{datetime.now().strftime('%H:%M:%S')}] watch-copy error "
                        f"({err_limit_str}): {exc}",
                        flush=True,
                    )
                    if not unlimited_net_retry and consec_errors >= max_net_err:
                        if bark_on_stall:
                            send_notification(
                                cfg.notify,
                                t(eff_lang, "copy_unreachable_title", name=Path(target_dir).name),
                                t(
                                    eff_lang,
                                    "copy_unreachable_body",
                                    host=lane.ssh_host,
                                    errors=consec_errors,
                                    err=str(exc)[:160],
                                ),
                            )
                        _output_result({"reason": "unreachable", "dir": target_dir, "error": str(exc)[:300]})
                        return 4
                    if max_wait_sec > 0 and (time.monotonic() - start_wall >= max_wait_sec):
                        _output_result(
                            {
                                "reason": "max_wait_reached",
                                "dir": target_dir,
                                "elapsed_s": round(time.monotonic() - start_wall, 1),
                                "consecutive_errors": consec_errors,
                                "error": str(exc)[:300],
                            }
                        )
                        return 5
                    _interruptible_sleep(retry_s, lambda: stop_requested, deadline=deadline_wall)
                    continue

                cur_sig = (snap.count, snap.total_bytes, snap.max_mtime)
                if cur_sig != prev_sig:
                    prev_sig = cur_sig
                    last_change_wall = now_wall
                    samples.append((now_wall, snap.count))
                    if len(samples) > 12:
                        samples.pop(0)

                unchanged = now_wall - last_change_wall
                rate, eta_s = _estimate_eta(samples, expected)
                gb = snap.total_bytes / (1024 ** 3)
                pct = (snap.count / expected * 100.0) if expected > 0 else 0.0
                eta_str = f" | ETA {format_duration(eta_s)}" if eta_s is not None else ""
                print(
                    f"[{datetime.now().strftime('%H:%M:%S')}] copy {Path(target_dir).name}: "
                    f"{snap.count}/{expected} ({pct:.1f}%) | {gb:.1f} GiB | writers={snap.open_writers} "
                    f"| stable={int(unchanged)}s{eta_str}",
                    flush=True,
                )

                state = evaluate_copy_state(
                    snap,
                    expected=expected,
                    unchanged_sec=unchanged,
                    stable_exact_sec=stable_exact_sec,
                    stable_near_sec=stable_near_sec,
                    stall_sec=stall_sec,
                )
                if state in ("completed_exact", "completed_near"):
                    if bark_done:
                        send_notification(
                            cfg.notify,
                            t(eff_lang, "copy_done_title", name=Path(target_dir).name),
                            t(
                                eff_lang,
                                "copy_done_body",
                                count=snap.count,
                                expected=expected,
                                gb=gb,
                                stable=int(unchanged),
                            ),
                        )
                    _output_result(
                        {
                            "reason": state,
                            "dir": target_dir,
                            "count": snap.count,
                            "expected": expected,
                            "total_gb": round(gb, 2),
                            "lane": lane.name,
                        }
                    )
                    return 0

                if state == "stalled":
                    if bark_on_stall:
                        send_notification(
                            cfg.notify,
                            t(eff_lang, "copy_stalled_title", name=Path(target_dir).name),
                            t(
                                eff_lang,
                                "copy_stalled_body",
                                count=snap.count,
                                expected=expected,
                                gb=gb,
                                minutes=int(unchanged // 60),
                            ),
                        )
                    _output_result(
                        {
                            "reason": "copy_stalled",
                            "dir": target_dir,
                            "count": snap.count,
                            "expected": expected,
                            "total_gb": round(gb, 2),
                            "unchanged_minutes": round(unchanged / 60.0, 1),
                        }
                    )
                    return 3

                if max_wait_sec > 0 and (now_wall - start_wall >= max_wait_sec):
                    _output_result(
                        {
                            "reason": "max_wait_reached",
                            "dir": target_dir,
                            "count": snap.count,
                            "expected": expected,
                            "total_gb": round(gb, 2),
                        }
                    )
                    return 5

                _interruptible_sleep(interval, lambda: stop_requested, deadline=deadline_wall)
    finally:
        signal.signal(signal.SIGINT, old_sigint)
        signal.signal(signal.SIGTERM, old_sigterm)

    _output_result({"reason": "stopped", "dir": target_dir})
    return 130
