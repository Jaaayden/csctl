"""Native cryosparc-tools v5.1 helpers for projects, workspaces, jobs, workflows, and blueprints."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from csctl.client import connect_cryosparc, resolve_lane_target
from csctl.config import CsctlConfig
from csctl.pipelines import _check_lane_allowed
from csctl.watch import format_duration, serialize_error_list


def _iso(val: Any) -> str:
    if isinstance(val, datetime):
        return val.isoformat()
    return str(val) if val is not None else ""


def _model_get(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _dump(obj: Any) -> dict[str, Any]:
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if isinstance(obj, dict):
        return dict(obj)
    return {}


def _load_job_register_specs(cs: Any, project_uid: str | None = None) -> list[dict[str, Any]]:
    puid = project_uid.upper() if project_uid else None
    if not puid:
        projs = list(cs.find_projects())
        if not projs:
            return []
        puid = projs[0].uid
    jr = _dump(cs.api.projects.get_job_register(puid))
    specs = jr.get("specs") or []
    return [_dump(s) for s in specs]


def list_projects(cfg: CsctlConfig) -> dict[str, Any]:
    cs = connect_cryosparc(cfg.instance)
    rows: list[dict[str, Any]] = []
    for p in cs.find_projects():
        m = _dump(p.model)
        size_b = int(m.get("size") or 0)
        rows.append(
            {
                "uid": p.uid,
                "title": p.title,
                "dir": m.get("project_dir") or str(p.dir),
                "archived": bool(m.get("archived", False)),
                "size_gb": round(size_b / (1024 ** 3), 2) if size_b > 0 else 0.0,
            }
        )
    return {"projects": rows}


def create_project(
    cfg: CsctlConfig,
    parent_path: str,
    title: str,
    *,
    desc: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if dry_run:
        return {
            "dry_run": True,
            "action": "create_project",
            "parent_path": parent_path,
            "title": title,
            "desc": desc,
        }
    cs = connect_cryosparc(cfg.instance, timeout=max(cfg.instance.timeout, 30))
    proj = cs.create_project(parent_path, title, desc=desc)
    return {
        "dry_run": False,
        "uid": proj.uid,
        "title": proj.title,
        "dir": str(proj.dir),
    }


def list_workspaces(cfg: CsctlConfig, project_uid: str) -> dict[str, Any]:
    puid = project_uid.upper()
    cs = connect_cryosparc(cfg.instance)
    proj = cs.find_project(puid)
    rows: list[dict[str, Any]] = []
    for w in proj.find_workspaces():
        m = _dump(w.model)
        rows.append(
            {
                "uid": w.uid,
                "title": w.title,
                "type": m.get("workspace_type", ""),
                "desc": m.get("description") or "",
            }
        )
    return {"project": puid, "workspaces": rows}


def create_workspace(
    cfg: CsctlConfig,
    project_uid: str,
    title: str,
    *,
    desc: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    puid = project_uid.upper()
    if dry_run:
        return {
            "dry_run": True,
            "action": "create_workspace",
            "project": puid,
            "title": title,
            "desc": desc,
        }
    cs = connect_cryosparc(cfg.instance)
    proj = cs.find_project(puid)
    ws = proj.create_workspace(title, desc=desc)
    return {"dry_run": False, "project": puid, "uid": ws.uid, "title": ws.title}


def job_info(cfg: CsctlConfig, project_uid: str, job_uid: str) -> dict[str, Any]:
    puid, juid = project_uid.upper(), job_uid.upper()
    cs = connect_cryosparc(cfg.instance)
    j = cs.find_job(puid, juid)
    m = j.model
    started_at = getattr(m, "started_at", None)
    completed_at = getattr(m, "completed_at", None)
    duration_s: float | None = None
    if isinstance(started_at, datetime) and isinstance(completed_at, datetime):
        duration_s = round((completed_at - started_at).total_seconds(), 1)
    elif isinstance(started_at, datetime):
        st_utc = started_at if started_at.tzinfo else started_at.replace(tzinfo=timezone.utc)
        duration_s = round((datetime.now(timezone.utc) - st_utc).total_seconds(), 1)

    res_alloc = getattr(m, "resources_allocated", None)
    slots = getattr(res_alloc, "slots", None)
    alloc_gpus = list(getattr(slots, "GPU", None) or [])

    inputs: dict[str, list[str]] = {}
    try:
        for k, v in m.spec.inputs.root.items():
            conns = getattr(v, "connections", None) or []
            if conns:
                inputs[k] = [f"{c.job_uid}:{c.output}" for c in conns]
    except Exception:
        pass

    outputs: dict[str, int | None] = {}
    try:
        for k, v in m.spec.outputs.root.items():
            ni = getattr(v, "num_items", None)
            outputs[k] = int(ni) if ni is not None else None
    except Exception:
        pass

    params: dict[str, Any] = {}
    try:
        for k, v in m.spec.params.model_dump().items():
            if v is not None:
                params[k] = v
    except Exception:
        pass

    try:
        ancestors = list(cs.api.jobs.find_ancestor_uids(puid, juid))
    except Exception:
        ancestors = []
    try:
        descendants = list(cs.api.jobs.find_descendant_uids(puid, juid))
    except Exception:
        descendants = []

    dir_sz = int(getattr(m, "job_dir_size", 0) or 0)
    inter_sz = int(getattr(m, "intermediate_results_size_bytes", 0) or 0)
    return {
        "project": puid,
        "job": juid,
        "type": j.type,
        "status": j.status,
        "title": getattr(m, "title", "") or "",
        "description": getattr(m, "description", "") or "",
        "workspace_uids": list(getattr(m, "workspace_uids", None) or []),
        "version": getattr(m, "version", "") or getattr(m, "version_created", "") or "",
        "lane": getattr(m, "queued_to_lane", None) or getattr(res_alloc, "lane", None),
        "hostname": getattr(m, "queued_to_hostname", None) or getattr(res_alloc, "hostname", None),
        "allocated_gpus": [int(g) for g in alloc_gpus],
        "started_at": _iso(started_at),
        "completed_at": _iso(completed_at),
        "duration_s": duration_s,
        "is_final_result": bool(getattr(m, "is_final_result", False)),
        "job_dir_size_mb": round(dir_sz / (1024 ** 2), 2) if dir_sz > 0 else 0.0,
        "intermediate_size_mb": round(inter_sz / (1024 ** 2), 2) if inter_sz > 0 else 0.0,
        "inputs": inputs,
        "outputs": outputs,
        "params": params,
        "ancestors": ancestors,
        "descendants": descendants,
        "errors_run": serialize_error_list(getattr(m, "errors_run", None)),
        "build_errors": serialize_error_list(getattr(m, "build_errors", None)),
    }


def job_logs(
    cfg: CsctlConfig,
    project_uid: str,
    job_uid: str,
    *,
    raw: bool = False,
    tail: int = 50,
    level: str | None = None,
) -> dict[str, Any]:
    puid, juid = project_uid.upper(), job_uid.upper()
    cs = connect_cryosparc(cfg.instance, timeout=max(cfg.instance.timeout, 30))
    if raw:
        txt = str(cs.api.jobs.get_log(puid, juid) or "")
        lines = txt.splitlines()
        selected = lines[-tail:] if tail > 0 else lines
        return {"project": puid, "job": juid, "mode": "raw", "total_lines": len(lines), "lines": selected}

    evs = cs.api.jobs.get_event_logs(puid, juid)
    rows: list[dict[str, str]] = []
    lvl_filter = level.lower().strip() if level else None
    for ev in evs:
        ev_type = str(getattr(ev, "type", "") or "")
        if lvl_filter and ev_type.lower() != lvl_filter:
            continue
        txt = str(getattr(ev, "text", "") or "").strip()
        if not txt:
            continue
        rows.append(
            {
                "ts": _iso(getattr(ev, "created_at", None)),
                "type": ev_type,
                "text": txt,
            }
        )
    selected = rows[-tail:] if tail > 0 else rows
    return {"project": puid, "job": juid, "mode": "events", "total_events": len(rows), "events": selected}


def list_job_types(
    cfg: CsctlConfig,
    *,
    project_uid: str | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    cs = connect_cryosparc(cfg.instance)
    specs = _load_job_register_specs(cs, project_uid)
    rows: list[dict[str, Any]] = []
    if specs:
        for s in specs:
            if s.get("hidden"):
                continue
            cat = str(s.get("category") or "")
            if category and cat.lower() != category.lower():
                continue
            rows.append(
                {
                    "type": s.get("type", ""),
                    "category": cat,
                    "title": s.get("title", ""),
                    "interactive": bool(s.get("interactive", False)),
                }
            )
    else:
        for jt in cs.api.jobs.get_types():
            rows.append({"type": str(jt), "category": "", "title": "", "interactive": False})
    rows.sort(key=lambda r: (r["category"], r["type"]))
    return {"count": len(rows), "job_types": rows}


def job_type_spec(
    cfg: CsctlConfig,
    job_type: str,
    *,
    project_uid: str | None = None,
) -> dict[str, Any]:
    cs = connect_cryosparc(cfg.instance)
    specs = _load_job_register_specs(cs, project_uid)
    found = next((s for s in specs if s.get("type") == job_type), None)
    if found is None:
        raise ValueError(f"Job type {job_type!r} not found in CryoSPARC job register.")
    params_out: dict[str, Any] = {}
    for pk, pv in (found.get("params") or {}).items():
        p = _dump(pv)
        params_out[pk] = {
            "type": p.get("type"),
            "default": p.get("default"),
            "title": p.get("title"),
            "enum": p.get("enum"),
        }
    return {
        "type": found.get("type"),
        "title": found.get("title"),
        "category": found.get("category"),
        "interactive": bool(found.get("interactive", False)),
        "description": found.get("description") or "",
        "inputs": found.get("inputs") or {},
        "outputs": found.get("outputs") or {},
        "params": params_out,
    }


def job_kill(cfg: CsctlConfig, project_uid: str, job_uid: str, *, dry_run: bool = False) -> dict[str, Any]:
    puid, juid = project_uid.upper(), job_uid.upper()
    if dry_run:
        return {"dry_run": True, "action": "kill", "project": puid, "job": juid}
    cs = connect_cryosparc(cfg.instance)
    j = cs.find_job(puid, juid)
    j.kill()
    j.refresh()
    return {"dry_run": False, "project": puid, "job": juid, "status": j.status}


def job_clear(
    cfg: CsctlConfig,
    project_uid: str,
    job_uid: str,
    *,
    descendants: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    puid, juid = project_uid.upper(), job_uid.upper()
    if dry_run:
        return {"dry_run": True, "action": "clear", "project": puid, "job": juid, "descendants": descendants}
    cs = connect_cryosparc(cfg.instance)
    j = cs.find_job(puid, juid)
    j.clear(descendants=descendants)
    j.refresh()
    return {"dry_run": False, "project": puid, "job": juid, "status": j.status}


def job_restart(cfg: CsctlConfig, project_uid: str, job_uid: str, *, dry_run: bool = False) -> dict[str, Any]:
    puid, juid = project_uid.upper(), job_uid.upper()
    if dry_run:
        return {"dry_run": True, "action": "restart", "project": puid, "job": juid}
    cs = connect_cryosparc(cfg.instance)
    j = cs.find_job(puid, juid)
    j.restart()
    j.refresh()
    return {"dry_run": False, "project": puid, "job": juid, "status": j.status}


def job_clone(
    cfg: CsctlConfig,
    project_uid: str,
    job_uid: str,
    *,
    workspace_uid: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    puid, juid = project_uid.upper(), job_uid.upper()
    wuid = workspace_uid.upper() if workspace_uid else None
    if dry_run:
        return {"dry_run": True, "action": "clone", "project": puid, "job": juid, "workspace": wuid}
    cs = connect_cryosparc(cfg.instance)
    j = cs.find_job(puid, juid)
    cloned = j.clone(workspace=wuid)
    return {"dry_run": False, "project": puid, "source_job": juid, "job": cloned.uid, "status": cloned.status}


def job_clone_chain(
    cfg: CsctlConfig,
    project_uid: str,
    start_job_uid: str,
    end_job_uid: str,
    *,
    workspace_uid: str | None = None,
    new_workspace_title: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    puid = project_uid.upper()
    suid, euid = start_job_uid.upper(), end_job_uid.upper()
    wuid = workspace_uid.upper() if workspace_uid else None
    if dry_run:
        return {
            "dry_run": True,
            "action": "clone_chain",
            "project": puid,
            "start_job": suid,
            "end_job": euid,
            "workspace": wuid,
            "new_workspace_title": new_workspace_title,
        }
    cs = connect_cryosparc(cfg.instance)
    kwargs: dict[str, Any] = {"start_job_uid": suid, "end_job_uid": euid}
    if wuid:
        kwargs["workspace_uid"] = wuid
    if new_workspace_title:
        kwargs["new_workspace_title"] = new_workspace_title
    res = cs.api.jobs.clone_chain(puid, **kwargs)
    return {"dry_run": False, "project": puid, "result": [_dump(r) if hasattr(r, "model_dump") else r for r in res] if isinstance(res, list) else (_dump(res) if hasattr(res, "model_dump") else res)}


def job_queue(
    cfg: CsctlConfig,
    project_uid: str,
    job_uid: str,
    *,
    lane: str | None = None,
    gpus: list[int] | None = None,
    oversubscribe: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    puid, juid = project_uid.upper(), job_uid.upper()
    _check_lane_allowed(cfg, lane)
    if dry_run:
        return {
            "dry_run": True,
            "action": "queue",
            "project": puid,
            "job": juid,
            "lane": lane,
            "gpus": gpus,
            "oversubscribe": oversubscribe,
        }
    cs = connect_cryosparc(cfg.instance)
    j = cs.find_job(puid, juid)
    if gpus and lane:
        lane_cfg = cfg.get_lane(lane)
        fb = lane_cfg.ssh_host.split("@")[-1] if (lane_cfg and lane_cfg.ssh_host) else lane
        target = resolve_lane_target(cs, lane, fallback=fb)
        j.queue(target=target, gpus=gpus, oversubscribe_gpus=oversubscribe)
    elif lane:
        j.queue(lane=lane)
    else:
        j.queue()
    j.refresh()
    return {
        "dry_run": False,
        "project": puid,
        "job": juid,
        "status": j.status,
        "lane": getattr(j.model, "queued_to_lane", lane),
    }


def job_set_final(
    cfg: CsctlConfig,
    project_uid: str,
    job_uid: str,
    *,
    final: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    puid, juid = project_uid.upper(), job_uid.upper()
    if dry_run:
        return {"dry_run": True, "action": "set_final", "project": puid, "job": juid, "final": final}
    cs = connect_cryosparc(cfg.instance)
    j = cs.find_job(puid, juid)
    j.set_final(final)
    j.refresh()
    return {"dry_run": False, "project": puid, "job": juid, "is_final_result": bool(getattr(j.model, "is_final_result", final))}


def clear_intermediate(
    cfg: CsctlConfig,
    project_uid: str,
    job_uid: str | None = None,
    *,
    always_keep_final: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    puid = project_uid.upper()
    juid = job_uid.upper() if job_uid else None
    if dry_run:
        return {
            "dry_run": True,
            "action": "clear_intermediate",
            "project": puid,
            "job": juid,
            "always_keep_final": always_keep_final,
        }
    cs = connect_cryosparc(cfg.instance, timeout=max(cfg.instance.timeout, 60))
    if juid:
        res = cs.api.jobs.clear_intermediate_results(puid, juid, always_keep_final=always_keep_final)
    else:
        res = cs.api.projects.clear_intermediate_results(puid, always_keep_final=always_keep_final)
    return {
        "dry_run": False,
        "project": puid,
        "job": juid,
        "result": _dump(res) if hasattr(res, "model_dump") else res,
    }


def job_apply_blueprint(
    cfg: CsctlConfig,
    project_uid: str,
    job_uid: str,
    blueprint_id: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    puid, juid = project_uid.upper(), job_uid.upper()
    if dry_run:
        return {
            "dry_run": True,
            "action": "apply_blueprint",
            "project": puid,
            "job": juid,
            "blueprint_id": blueprint_id,
        }
    cs = connect_cryosparc(cfg.instance)
    res = cs.api.jobs.apply_blueprint(puid, juid, blueprint_id=blueprint_id)
    return {"dry_run": False, "project": puid, "job": juid, "blueprint_id": blueprint_id, "result": _dump(res) if hasattr(res, "model_dump") else res}


def list_workflows(cfg: CsctlConfig) -> dict[str, Any]:
    cs = connect_cryosparc(cfg.instance)
    rows: list[dict[str, Any]] = []
    for wf in cs.api.workflows.find():
        d = _dump(wf)
        desc_lines = (d.get("description") or "").splitlines()
        rows.append(
            {
                "id": d.get("id", ""),
                "title": d.get("title", ""),
                "category": d.get("category", ""),
                "pinned": bool(d.get("pinned", False)),
                "description": desc_lines[0][:100] if desc_lines else "",
            }
        )
    return {"count": len(rows), "workflows": rows}


def list_blueprints(cfg: CsctlConfig, *, job_type: str | None = None) -> dict[str, Any]:
    cs = connect_cryosparc(cfg.instance)
    kwargs: dict[str, Any] = {}
    if job_type:
        kwargs["job_type"] = job_type
    rows: list[dict[str, Any]] = []
    for bp in cs.api.blueprints.find(**kwargs):
        d = _dump(bp)
        rows.append(
            {
                "id": d.get("id", ""),
                "title": d.get("title", ""),
                "job_type": d.get("jobType") or d.get("job_type") or "",
                "pinned": bool(d.get("pinned", False)),
            }
        )
    return {"count": len(rows), "blueprints": rows}


def format_projects_text(data: dict[str, Any]) -> str:
    lines = [f"Projects ({len(data['projects'])}):"]
    for p in data["projects"]:
        arch = " [archived]" if p.get("archived") else ""
        lines.append(f"- {p['uid']:5s} {p['title']}{arch} | {p['size_gb']:.2f} GiB | {p['dir']}")
    return "\n".join(lines)


def format_workspaces_text(data: dict[str, Any]) -> str:
    lines = [f"Project {data['project']} Workspaces ({len(data['workspaces'])}):"]
    for w in data["workspaces"]:
        lines.append(f"- {w['uid']:5s} {w['title']} ({w['type']})")
    return "\n".join(lines)


def format_job_info_text(d: dict[str, Any]) -> str:
    outs = ", ".join(f"{k}={v}" for k, v in d["outputs"].items() if v is not None)
    gpus = f" gpus={d['allocated_gpus']}" if d["allocated_gpus"] else ""
    lines = [
        f"{d['project']}-{d['job']} | {d['type']} | {d['status']} | @{d['lane'] or '-'}{gpus} | dur={format_duration(d['duration_s'])}",
        f"Title: {d['title'] or '-'} | Final: {d['is_final_result']} | Dir: {d['job_dir_size_mb']} MiB | Intermediate: {d['intermediate_size_mb']} MiB",
    ]
    if d["inputs"]:
        lines.append("Inputs: " + ", ".join(f"{k}={','.join(v)}" for k, v in d["inputs"].items()))
    if outs:
        lines.append(f"Outputs: {outs}")
    if d["ancestors"]:
        lines.append(f"Ancestors ({len(d['ancestors'])}): {', '.join(d['ancestors'][:12])}{' ...' if len(d['ancestors']) > 12 else ''}")
    if d["descendants"]:
        lines.append(f"Descendants ({len(d['descendants'])}): {', '.join(d['descendants'][:12])}{' ...' if len(d['descendants']) > 12 else ''}")
    if d["errors_run"]:
        lines.append(f"Run errors: {len(d['errors_run'])}")
    return "\n".join(lines)


def format_job_logs_text(d: dict[str, Any]) -> str:
    if d["mode"] == "raw":
        header = f"{d['project']}-{d['job']} raw log (showing {len(d['lines'])}/{d['total_lines']} lines):"
        return "\n".join([header, *d["lines"]])
    header = f"{d['project']}-{d['job']} events (showing {len(d['events'])}/{d['total_events']}):"
    lines = [f"[{e['ts'][:19]}] ({e['type']}) {e['text']}" for e in d["events"]]
    return "\n".join([header, *lines])


def format_job_types_text(d: dict[str, Any]) -> str:
    lines = [f"Job types ({d['count']}):"]
    for r in d["job_types"]:
        tag = " [interactive]" if r["interactive"] else ""
        lines.append(f"- {r['type']:38s} {r['category']:18s} {r['title']}{tag}".rstrip())
    return "\n".join(lines)


def format_job_spec_text(d: dict[str, Any]) -> str:
    lines = [
        f"{d['type']} — {d['title']} (category={d['category']}, interactive={d['interactive']})",
        f"Inputs: {', '.join(sorted((d.get('inputs') or {}).keys())) or '-'}",
        f"Outputs: {', '.join(sorted((d.get('outputs') or {}).keys())) or '-'}",
        f"Params ({len(d.get('params') or {})}):",
    ]
    for pk, pv in sorted((d.get("params") or {}).items())[:40]:
        lines.append(f"  - {pk}: {pv.get('type')} (default={pv.get('default')!r}) — {pv.get('title') or ''}")
    if len(d.get("params") or {}) > 40:
        lines.append(f"  ... (+{len(d['params']) - 40} more; use --json for full schema)")
    return "\n".join(lines)


def format_workflows_text(d: dict[str, Any]) -> str:
    lines = [f"Workflows ({d['count']}):"]
    for w in d["workflows"]:
        lines.append(f"- {w['id']} | {w['category']:12s} | {w['title']}")
    return "\n".join(lines)


def format_blueprints_text(d: dict[str, Any]) -> str:
    lines = [f"Blueprints ({d['count']}):"]
    for b in d["blueprints"]:
        lines.append(f"- {b['id']} | {b['job_type'] or '-':24s} | {b['title']}")
    return "\n".join(lines)
