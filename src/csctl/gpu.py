"""GPU cluster inspection and dynamic lane/GPU count recommendation."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any

from csctl.client import connect_cryosparc, ssh_run
from csctl.config import CsctlConfig, LaneConfig


@dataclass
class GpuInfo:
    index: int
    uuid: str
    util_pct: int
    mem_used_mb: int
    mem_total_mb: int
    power_w: float
    clean_free: bool


@dataclass
class LaneStatus:
    name: str
    ssh_host: str
    ok: bool
    error: str = ""
    gpus: list[GpuInfo] = field(default_factory=list)
    clean_free_indices: list[int] = field(default_factory=list)
    mem_total_gb: int | None = None
    mem_avail_gb: int | None = None
    source: str = "ssh"

    @property
    def total_gpus(self) -> int:
        return len(self.gpus)

    @property
    def free_count(self) -> int:
        return len(self.clean_free_indices)


def _parse_int(val: str, default: int = 0) -> int:
    try:
        return int(float(val.strip().split()[0]))
    except (ValueError, IndexError):
        return default


def _parse_float(val: str, default: float = 0.0) -> float:
    try:
        return float(val.strip().split()[0])
    except (ValueError, IndexError):
        return default


def parse_nvidia_smi_output(raw: str, *, mem_free_threshold_mb: int = 150) -> tuple[list[GpuInfo], int | None, int | None]:
    """Parse combined nvidia-smi + compute-apps + free -g output."""
    sections = raw.split("===SPLIT===")
    gpu_lines = sections[0].strip().splitlines() if len(sections) >= 1 else []
    app_lines = sections[1].strip().splitlines() if len(sections) >= 2 else []
    mem_lines = sections[2].strip().splitlines() if len(sections) >= 3 else []

    busy_uuids: set[str] = set()
    for line in app_lines:
        s = line.strip()
        if not s or "No running processes" in s:
            continue
        uuid = s.split(",")[0].strip()
        if uuid:
            busy_uuids.add(uuid)

    gpus: list[GpuInfo] = []
    for line in gpu_lines:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        idx = _parse_int(parts[0])
        uuid = parts[1]
        util = _parse_int(parts[2])
        mem_used = _parse_int(parts[3])
        mem_total = _parse_int(parts[4])
        power = _parse_float(parts[5]) if len(parts) >= 6 else 0.0
        clean = (uuid not in busy_uuids) and (mem_used < mem_free_threshold_mb)
        gpus.append(
            GpuInfo(
                index=idx,
                uuid=uuid,
                util_pct=util,
                mem_used_mb=mem_used,
                mem_total_mb=mem_total,
                power_w=power,
                clean_free=clean,
            )
        )

    mem_total_gb: int | None = None
    mem_avail_gb: int | None = None
    for line in mem_lines:
        if line.startswith("Mem:"):
            cols = line.split()
            if len(cols) >= 7:
                mem_total_gb = _parse_int(cols[1])
                mem_avail_gb = _parse_int(cols[6])
            elif len(cols) >= 4:
                mem_total_gb = _parse_int(cols[1])
                mem_avail_gb = _parse_int(cols[3])
    return gpus, mem_total_gb, mem_avail_gb


def query_lane_gpu(lane: LaneConfig, *, timeout: int = 15) -> LaneStatus:
    if not lane.ssh_host:
        return LaneStatus(name=lane.name, ssh_host="", ok=False, error="ssh_host not configured")
    cmd = (
        "nvidia-smi --query-gpu=index,uuid,utilization.gpu,memory.used,memory.total,power.draw "
        "--format=csv,noheader; "
        "echo '===SPLIT==='; "
        "nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_memory "
        "--format=csv,noheader; "
        "echo '===SPLIT==='; "
        "free -g 2>/dev/null || true"
    )
    try:
        res = ssh_run(lane.ssh_host, cmd, timeout=timeout)
    except Exception as exc:
        return LaneStatus(name=lane.name, ssh_host=lane.ssh_host, ok=False, error=str(exc))

    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip().splitlines()
        msg = err[-1] if err else f"ssh exited {res.returncode}"
        return LaneStatus(name=lane.name, ssh_host=lane.ssh_host, ok=False, error=msg)

    gpus, mem_total_gb, mem_avail_gb = parse_nvidia_smi_output(res.stdout)
    free_idx = [g.index for g in gpus if g.clean_free]
    return LaneStatus(
        name=lane.name,
        ssh_host=lane.ssh_host,
        ok=True,
        gpus=gpus,
        clean_free_indices=free_idx,
        mem_total_gb=mem_total_gb,
        mem_avail_gb=mem_avail_gb,
    )


def _path_matches_prefixes(data_path: str | None, prefixes: list[str]) -> bool:
    if not data_path or not prefixes:
        return False
    norm = data_path.rstrip("/")
    for p in prefixes:
        pp = p.rstrip("/")
        if not pp:
            continue
        if norm == pp or norm.startswith(pp + "/"):
            return True
    return False


def choose_gpu_count(lane: LaneConfig, status: LaneStatus, *, max_fast: bool = False) -> int:
    """Compute safe immediate GPU count without oversubscribing or queueing idle wait."""
    avail = status.free_count
    if avail <= 0:
        return 0
    if max_fast:
        return min(avail, lane.max_gpus)
    if status.total_gpus > 0 and avail == status.total_gpus:
        return min(lane.gpus_idle, avail, lane.max_gpus)
    return min(lane.gpus_busy, avail, lane.max_gpus)


def recommend_lane(
    cfg: CsctlConfig,
    statuses: dict[str, LaneStatus],
    *,
    data_path: str | None = None,
    max_fast: bool = False,
) -> dict[str, Any]:
    """Select the best enabled lane and GPU allocation given storage affinity & occupancy."""
    enabled = cfg.enabled_lanes()
    if not enabled:
        return {"lane": None, "num_gpus": 0, "gpu_indices": [], "reason": "no enabled lanes configured"}

    local_hits = [l for l in enabled if _path_matches_prefixes(data_path, l.local_paths)]
    shared_hits = [l for l in enabled if _path_matches_prefixes(data_path, l.shared_paths)]

    def free_of(lane: LaneConfig) -> int:
        st = statuses.get(lane.name)
        return st.free_count if (st and st.ok) else -1

    def ok_of(lane: LaneConfig) -> bool:
        st = statuses.get(lane.name)
        return bool(st and st.ok)

    chosen: LaneConfig | None = None
    reason = ""

    # 1) Data on a node's local disk: prefer it unless saturated/offline and another lane has free GPUs.
    if local_hits:
        best_local = max(local_hits, key=lambda l: (free_of(l), l.shared_priority))
        alternatives = [l for l in enabled if l.name != best_local.name and ok_of(l) and free_of(l) > 0]
        if ok_of(best_local) and free_of(best_local) > 0:
            chosen = best_local
            reason = f"local storage affinity ({data_path})"
        elif alternatives:
            best_alt = max(alternatives, key=lambda l: (free_of(l), l.shared_priority))
            chosen = best_alt
            reason = f"local lane {best_local.name} has no free GPUs; spillover to {best_alt.name}"
        else:
            chosen = best_local
            reason = f"local storage affinity ({data_path}) (no free GPUs anywhere)"

    # 2) Data on shared network storage: follow shared_priority unless primary is noticeably busier.
    elif shared_hits:
        ranked = sorted(shared_hits, key=lambda l: (l.shared_priority, free_of(l)), reverse=True)
        primary = ranked[0]
        others = [l for l in ranked[1:] if ok_of(l)]
        if ok_of(primary) and free_of(primary) > 0:
            # Switch only if an alternative has significantly more free GPUs (e.g. primary <= 1 free and alt >= 4, or gap >= 4)
            better_alt = max(others, key=free_of, default=None)
            if better_alt and (
                (free_of(primary) <= 1 and free_of(better_alt) >= 3)
                or (free_of(better_alt) - free_of(primary) >= 4)
            ):
                chosen = better_alt
                reason = (
                    f"primary shared lane {primary.name} busy ({free_of(primary)} free) "
                    f"-> switched to {better_alt.name} ({free_of(better_alt)} free)"
                )
            else:
                chosen = primary
                reason = f"shared storage priority ({data_path}, priority={primary.shared_priority})"
        else:
            free_others = [l for l in others if free_of(l) > 0]
            if free_others:
                best_alt = max(free_others, key=lambda l: (free_of(l), l.shared_priority))
                chosen = best_alt
                reason = f"primary shared lane {primary.name} unavailable/full; switched to {best_alt.name}"
            else:
                chosen = primary
                reason = f"shared storage priority ({data_path}) (no free GPUs)"

    # 3) No path match: default_lane if free and not noticeably busier than alternatives, else lane with most free GPUs.
    else:
        default_lane = cfg.get_lane(cfg.scheduler.default_lane) if cfg.scheduler.default_lane else None
        best_overall = max(enabled, key=lambda l: (free_of(l), l.shared_priority))
        if default_lane and default_lane in enabled and ok_of(default_lane) and free_of(default_lane) > 0:
            if best_overall.name != default_lane.name and ok_of(best_overall) and (
                (free_of(default_lane) <= 1 and free_of(best_overall) >= 3)
                or (free_of(best_overall) - free_of(default_lane) >= 3)
            ):
                chosen = best_overall
                reason = (
                    f"default lane {default_lane.name} busy ({free_of(default_lane)} free) "
                    f"-> switched to {best_overall.name} ({free_of(best_overall)} free)"
                )
            else:
                chosen = default_lane
                reason = "configured default_lane"
        else:
            chosen = best_overall
            reason = "most clean free GPUs"

    st = statuses.get(chosen.name)
    if st and st.ok:
        n_gpus = choose_gpu_count(chosen, st, max_fast=max_fast)
        gpu_indices = st.clean_free_indices[:n_gpus]
    else:
        n_gpus = 0
        gpu_indices = []

    return {
        "lane": chosen.name,
        "ssh_host": chosen.ssh_host,
        "num_gpus": n_gpus,
        "gpu_indices": gpu_indices,
        "free_gpus_total": st.free_count if (st and st.ok) else None,
        "reason": reason,
    }


def _fetch_active_cs_jobs_with_client(cs: Any) -> list[dict[str, Any]]:
    """Fetch active jobs across all projects using a single batched jobs.find() call."""
    active: list[dict[str, Any]] = []
    try:
        puids = [p.uid for p in cs.find_projects()]
        if not puids:
            return []
        jobs = cs.api.jobs.find(
            project_uid=puids,
            status=["queued", "launched", "started", "running", "waiting"],
        )
        for j in jobs:
            spec = getattr(j, "spec", None)
            res_alloc = getattr(j, "resources_allocated", None)
            slots = getattr(res_alloc, "slots", None)
            alloc_gpus = list(getattr(slots, "GPU", None) or [])
            lane = getattr(j, "queued_to_lane", None) or getattr(res_alloc, "lane", None)
            active.append(
                {
                    "project": getattr(j, "project_uid", None),
                    "job": getattr(j, "uid", None),
                    "type": getattr(spec, "type", "") or "",
                    "status": getattr(j, "status", None),
                    "lane": lane,
                    "allocated_gpus": [int(g) for g in alloc_gpus],
                }
            )
    except Exception:
        return []
    return active


def _fetch_active_cs_jobs(cfg: CsctlConfig) -> list[dict[str, Any]]:
    try:
        cs = connect_cryosparc(cfg.instance, timeout=min(cfg.instance.timeout, 10))
        return _fetch_active_cs_jobs_with_client(cs)
    except Exception:
        return []


def query_lane_gpu_via_api(
    lane: LaneConfig,
    nodes: list[Any],
    active_jobs: list[dict[str, Any]],
) -> LaneStatus:
    """Estimate lane GPU availability from CryoSPARC API when SSH is not configured."""
    target_node = next((n for n in nodes if getattr(n, "lane", None) == lane.name), None)
    if target_node is None:
        return LaneStatus(
            name=lane.name,
            ssh_host="",
            ok=False,
            error="lane not found in CryoSPARC nodes",
            source="cryosparc_api",
        )
    cfg_obj = getattr(target_node, "config", None)
    cfg_gpus = list(getattr(cfg_obj, "gpus", None) or [])
    res_slots = getattr(cfg_obj, "resource_slots", None)
    slot_gpus = list(getattr(res_slots, "GPU", None) or [])

    total_mem_by_idx: dict[int, int] = {}
    gpu_indices: list[int] = []
    if cfg_gpus:
        for g in cfg_gpus:
            gid = int(getattr(g, "id", 0))
            mem_bytes = int(getattr(g, "mem", 0) or 0)
            gpu_indices.append(gid)
            total_mem_by_idx[gid] = mem_bytes // (1024 * 1024)
    elif slot_gpus:
        gpu_indices = [int(g) for g in slot_gpus]

    busy_indices: set[int] = set()
    for j in active_jobs:
        if j.get("lane") == lane.name and j.get("status") in ("launched", "started", "running"):
            for g in j.get("allocated_gpus") or []:
                busy_indices.add(int(g))

    gpus = [
        GpuInfo(
            index=idx,
            uuid=f"api-gpu-{idx}",
            util_pct=0,
            mem_used_mb=0,
            mem_total_mb=total_mem_by_idx.get(idx, 0),
            power_w=0.0,
            clean_free=idx not in busy_indices,
        )
        for idx in sorted(set(gpu_indices))
    ]
    free_idx = [g.index for g in gpus if g.clean_free]
    return LaneStatus(
        name=lane.name,
        ssh_host="",
        ok=True,
        gpus=gpus,
        clean_free_indices=free_idx,
        source="cryosparc_api",
    )


def inspect_cluster(
    cfg: CsctlConfig,
    *,
    data_path: str | None = None,
    max_fast: bool = False,
    include_jobs: bool = True,
) -> dict[str, Any]:
    """Query enabled lanes via SSH (or CryoSPARC API fallback) and recommend allocation."""
    lanes = cfg.enabled_lanes()
    ssh_lanes = [l for l in lanes if l.ssh_host]
    api_lanes = [l for l in lanes if not l.ssh_host]
    statuses: dict[str, LaneStatus] = {}
    if ssh_lanes:
        with ThreadPoolExecutor(max_workers=max(1, len(ssh_lanes))) as ex:
            results = list(ex.map(query_lane_gpu, ssh_lanes))
        for st in results:
            statuses[st.name] = st

    active_jobs: list[dict[str, Any]] = []
    if api_lanes or include_jobs:
        try:
            cs = connect_cryosparc(cfg.instance, timeout=min(cfg.instance.timeout, 15))
            active_jobs = _fetch_active_cs_jobs_with_client(cs)
            if api_lanes:
                nodes = list(cs.api.resources.find_nodes())
                for lane in api_lanes:
                    statuses[lane.name] = query_lane_gpu_via_api(lane, nodes, active_jobs)
        except Exception as exc:
            for lane in api_lanes:
                statuses[lane.name] = LaneStatus(
                    name=lane.name,
                    ssh_host="",
                    ok=False,
                    error=str(exc),
                    source="cryosparc_api",
                )

    rec = recommend_lane(cfg, statuses, data_path=data_path, max_fast=max_fast)
    if not include_jobs:
        active_jobs = []

    return {
        "data_path": data_path,
        "max_fast": max_fast,
        "disabled_lanes": list(cfg.scheduler.disabled_lanes),
        "lanes": [asdict(statuses[l.name]) for l in lanes if l.name in statuses],
        "active_jobs": active_jobs,
        "recommendation": rec,
    }


def format_cluster_text(info: dict[str, Any]) -> str:
    lines: list[str] = []
    for l in info["lanes"]:
        if not l["ok"]:
            src = f" [{l.get('source')}]" if l.get("source") == "cryosparc_api" else ""
            lines.append(f"- {l['name']} ({l['ssh_host'] or 'api'}){src}: ERROR {l['error']}")
            continue
        free_list = l["clean_free_indices"]
        tot = len(l["gpus"])
        mem_s = (
            f"RAM {l['mem_avail_gb']}/{l['mem_total_gb']} GiB avail"
            if l["mem_avail_gb"] is not None
            else ""
        )
        busy_cnt = tot - len(free_list)
        src_tag = " [api-only]" if l.get("source") == "cryosparc_api" else ""
        lines.append(
            f"- {l['name']}: {len(free_list)}/{tot} free {free_list} (busy={busy_cnt}) {mem_s}{src_tag}".rstrip()
        )
    rec = info["recommendation"]
    lines.append(
        f"Recommended: lane={rec['lane']} gpus={rec['num_gpus']} indices={rec['gpu_indices']} ({rec['reason']})"
    )
    if info.get("active_jobs"):
        job_strs = [f"{j['project']}-{j['job']}:{j['status']}@{j['lane'] or '-'}" for j in info["active_jobs"][:8]]
        more = f" (+{len(info['active_jobs']) - 8} more)" if len(info["active_jobs"]) > 8 else ""
        lines.append("Active jobs: " + ", ".join(job_strs) + more)
    return "\n".join(lines)
