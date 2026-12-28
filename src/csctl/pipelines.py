"""Verified CryoSPARC v5.1 pipeline builders with --dry-run and safety assertions."""

from __future__ import annotations

import fnmatch
import json
import math
import os
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from csctl.client import connect_cryosparc, pick_ssh_lane, resolve_lane_target, ssh_run, with_retry
from csctl.config import ConfigError, CsctlConfig, MicroscopePreset


def _set_if(params: dict[str, Any], key: str, value: Any) -> None:
    if value is not None:
        params[key] = value


ConnRef = tuple[str, str]
ConnValue = ConnRef | list[ConnRef]


@dataclass
class JobSpec:
    alias: str
    jtype: str
    connections: dict[str, ConnValue] = field(default_factory=dict)
    slots_override: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    title: str = ""
    interactive: bool = False
    lane: str | None = None
    target_gpus: list[int] | None = None
    oversubscribe_gpus: bool = False


def parse_ref(spec: str) -> ConnRef:
    if ":" not in spec:
        raise ValueError(f"Expected JOB:OUTPUT format, got {spec!r}")
    j, o = spec.split(":", 1)
    return j.strip().upper(), o.strip()


def parse_refs(spec: str) -> list[ConnRef]:
    parts = [p.strip() for p in spec.split(",") if p.strip()]
    if not parts:
        raise ValueError(f"Expected at least one JOB:OUTPUT ref, got {spec!r}")
    return [parse_ref(p) for p in parts]


def _parse_conn(spec: str) -> ConnValue:
    refs = parse_refs(spec)
    return refs[0] if len(refs) == 1 else refs


def _detect_movie_paths_remote(
    ssh_host: str,
    data_dir: str,
    preset: MicroscopePreset,
) -> dict[str, Any]:
    """Derive exact non-recursive movie glob (excluding *_gain.*) and unique gainref path."""
    script = f"""
import fnmatch, glob, json, os
root = {data_dir!r}.rstrip("/")
exts = [e.lower() for e in {preset.extensions!r}]
gain_exts = [e.lower() for e in {preset.gain_extensions!r}]
excludes = [p.lower() for p in {preset.exclude_patterns!r}]

if not os.path.isdir(root):
    print(json.dumps({{"error": f"Directory not found: {{root}}"}}))
    raise SystemExit(0)

# Collect movies by relative depth & parent pattern
movie_dirs = {{}}
gain_candidates = []
for dp, _, fns in os.walk(root):
    rel = os.path.relpath(dp, root)
    parts = [] if rel == "." else rel.split(os.sep)
    for fn in fns:
        low = fn.lower()
        fp = os.path.join(dp, fn)
        is_gain_name = any(fnmatch.fnmatch(low, p) for p in excludes) or "gain" in low
        if low.endswith(tuple(gain_exts)) and not low.endswith("_fractions.tiff") and not low.endswith("_fractions.tif"):
            if low.endswith(tuple(gain_exts)):
                # Only treat .mrc/.gain as gainref, or explicitly named gain files
                if low.endswith((".gain", ".mrc")) or is_gain_name:
                    gain_candidates.append(fp)
                    continue
        if low.endswith(tuple(exts)) and not any(fnmatch.fnmatch(low, p) for p in excludes):
            depth = len(parts)
            movie_dirs.setdefault(depth, []).append((parts, fn, fp))

if not movie_dirs:
    print(json.dumps({{"error": f"No movies matching {{exts}} found under {{root}}"}}))
    raise SystemExit(0)

# Prefer the depth containing the most movie files
best_depth = max(movie_dirs.keys(), key=lambda d: len(movie_dirs[d]))
items = movie_dirs[best_depth]
names = [fn for _, fn, _ in items]
if any(n.lower().endswith("_fractions.tiff") for n in names):
    leaf_pat = "*_fractions.tiff"
elif any(n.lower().endswith("_fractions.tif") for n in names):
    leaf_pat = "*_fractions.tif"
else:
    # Pick most frequent extension at best depth
    ext_counts = {{}}
    for n in names:
        ext = os.path.splitext(n)[1]
        ext_counts[ext] = ext_counts.get(ext, 0) + 1
    best_ext = max(ext_counts.keys(), key=lambda e: ext_counts[e])
    leaf_pat = f"*{{best_ext}}"

if best_depth == 0:
    blob_glob = os.path.join(root, leaf_pat)
else:
    wildcard_segs = []
    for i in range(best_depth):
        uniq = sorted({{p[i] for p, _, _ in items}})
        if len(uniq) == 1:
            wildcard_segs.append(uniq[0])
        elif all(u.startswith("GridSquare") for u in uniq):
            wildcard_segs.append("GridSquare*")
        else:
            wildcard_segs.append("*")
    blob_glob = os.path.join(root, *wildcard_segs, leaf_pat)

matched = glob.glob(blob_glob)
# Filter out accidental gain matches check
gain_leaks = [m for m in matched if any(fnmatch.fnmatch(os.path.basename(m).lower(), p) for p in excludes)]

# Prioritize preferred gain extensions
preferred_gains = [g for g in gain_candidates if os.path.splitext(g)[1].lower() == gain_exts[0]] if gain_exts else []
chosen_pool = preferred_gains if preferred_gains else gain_candidates
chosen_pool = sorted(set(chosen_pool))

print(json.dumps({{
    "blob_paths": blob_glob,
    "matched_count": len(matched),
    "gain_leaks": len(gain_leaks),
    "gain_candidates": chosen_pool,
    "all_gain_candidates": sorted(set(gain_candidates)),
}}))
"""
    res = ssh_run(ssh_host, "python3 -", timeout=40, stdin_text=script)
    if res.returncode != 0:
        raise RuntimeError(f"Remote movie path detection failed: {(res.stderr or res.stdout)[:250]}")
    data = json.loads(res.stdout.strip().splitlines()[-1])
    if "error" in data:
        raise RuntimeError(data["error"])
    return data


def _detect_movie_paths_api(
    cs: Any,
    data_dir: str,
    preset: MicroscopePreset,
    *,
    max_depth: int = 3,
    max_dirs: int = 500,
) -> dict[str, Any]:
    """Derive movie glob and unique gainref via CryoSPARC instance.browse_files (no SSH)."""
    root = data_dir.rstrip("/")
    exts = tuple(e.lower() for e in preset.extensions)
    gain_exts = tuple(e.lower() for e in preset.gain_extensions)
    excludes = [p.lower() for p in preset.exclude_patterns]

    movie_dirs: dict[int, list[tuple[list[str], str, str]]] = {}
    gain_candidates: list[str] = []
    queue: deque[tuple[str, list[str]]] = deque([(root, [])])
    visited = 0

    while queue and visited < max_dirs:
        cur, rel_parts = queue.popleft()
        visited += 1
        resp = cs.api.instance.browse_files(abs_path_glob=f"{cur}/*")
        entries = getattr(resp, "files", None) or []
        for entry in entries:
            fn = getattr(entry, "file_name", "") or ""
            fp = getattr(entry, "path_abs", "") or os.path.join(cur, fn)
            etype = getattr(entry, "type", "")
            if etype == "dir":
                if len(rel_parts) < max_depth:
                    queue.append((fp.rstrip("/"), rel_parts + [fn]))
                continue
            low = fn.lower()
            is_gain_name = any(fnmatch.fnmatch(low, p) for p in excludes) or "gain" in low
            if gain_exts and low.endswith(gain_exts) and not low.endswith(("_fractions.tiff", "_fractions.tif")):
                if low.endswith((".gain", ".mrc")) or is_gain_name:
                    gain_candidates.append(fp)
                    continue
            if exts and low.endswith(exts) and not any(fnmatch.fnmatch(low, p) for p in excludes):
                movie_dirs.setdefault(len(rel_parts), []).append((rel_parts, fn, fp))

    if not movie_dirs:
        raise RuntimeError(f"No movies matching {list(exts)} found under {root} via CryoSPARC browse_files.")

    best_depth = max(movie_dirs.keys(), key=lambda d: len(movie_dirs[d]))
    items = movie_dirs[best_depth]
    names = [fn for _, fn, _ in items]
    if any(n.lower().endswith("_fractions.tiff") for n in names):
        leaf_pat = "*_fractions.tiff"
    elif any(n.lower().endswith("_fractions.tif") for n in names):
        leaf_pat = "*_fractions.tif"
    else:
        ext_counts: dict[str, int] = {}
        for n in names:
            ext = os.path.splitext(n)[1]
            ext_counts[ext] = ext_counts.get(ext, 0) + 1
        best_ext = max(ext_counts.keys(), key=lambda e: ext_counts[e])
        leaf_pat = f"*{best_ext}"

    if best_depth == 0:
        blob_glob = os.path.join(root, leaf_pat)
    else:
        wildcard_segs = []
        for i in range(best_depth):
            uniq = sorted({p[i] for p, _, _ in items})
            if len(uniq) == 1:
                wildcard_segs.append(uniq[0])
            elif all(u.startswith("GridSquare") for u in uniq):
                wildcard_segs.append("GridSquare*")
            else:
                wildcard_segs.append("*")
        blob_glob = os.path.join(root, *wildcard_segs, leaf_pat)

    matched_files = [fp for _, _, fp in items]
    gain_leaks = [
        m for m in matched_files if any(fnmatch.fnmatch(os.path.basename(m).lower(), p) for p in excludes)
    ]
    preferred_gains = (
        [g for g in gain_candidates if os.path.splitext(g)[1].lower() == gain_exts[0]] if gain_exts else []
    )
    chosen_pool = sorted(set(preferred_gains if preferred_gains else gain_candidates))
    return {
        "blob_paths": blob_glob,
        "matched_count": len(matched_files),
        "gain_leaks": len(gain_leaks),
        "gain_candidates": chosen_pool,
        "all_gain_candidates": sorted(set(gain_candidates)),
        "source": "cryosparc_api",
    }


def _execute_specs(
    cfg: CsctlConfig,
    project_uid: str,
    workspace_uid: str,
    specs: list[JobSpec],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute a chain of JobSpecs (resolving symbolic aliases) or return dry-run JSON."""
    if dry_run:
        def _ser_conn(val: ConnValue) -> list[Any]:
            return [list(pair) for pair in val] if isinstance(val, list) else list(val)

        return {
            "dry_run": True,
            "project": project_uid.upper(),
            "workspace": workspace_uid.upper(),
            "jobs": [
                {
                    "alias": s.alias,
                    "type": s.jtype,
                    "title": s.title,
                    "interactive": s.interactive,
                    "lane": s.lane,
                    "target_gpus": s.target_gpus,
                    "connections": {k: _ser_conn(v) for k, v in s.connections.items()},
                    "slots_override": {k: [list(pair) for pair in v] for k, v in s.slots_override.items()},
                    "params": s.params,
                }
                for s in specs
            ],
        }

    cs = connect_cryosparc(cfg.instance, timeout=max(cfg.instance.timeout, 30))
    proj = with_retry(lambda: cs.find_project(project_uid.upper()))
    ws = with_retry(lambda: proj.find_workspace(workspace_uid.upper()))
    alias_to_uid: dict[str, str] = {}
    created: list[dict[str, Any]] = []

    for s in specs:
        def _resolve_uid(ref: str) -> str:
            return alias_to_uid.get(ref, ref)

        def _resolve_conn(val: ConnValue) -> ConnValue:
            if isinstance(val, list):
                return [(_resolve_uid(r), o) for r, o in val]
            return (_resolve_uid(val[0]), val[1])

        if s.slots_override:
            job = with_retry(lambda s=s: ws.create_job(s.jtype, params=s.params, title=s.title or None))
            for slot_name, conn_val in s.connections.items():
                pairs = conn_val if isinstance(conn_val, list) else [conn_val]
                for src_ref, src_out in pairs:
                    src_uid = _resolve_uid(src_ref)
                    if slot_name in s.slots_override:
                        with_retry(
                            lambda job=job, sn=slot_name, su=src_uid, so=src_out, sl=s.slots_override[slot_name]: job.connect(
                                sn, su, so, slots=sl
                            )
                        )
                    else:
                        with_retry(lambda job=job, sn=slot_name, su=src_uid, so=src_out: job.connect(sn, su, so))
        else:
            conns = {k: _resolve_conn(v) for k, v in s.connections.items()}
            job = with_retry(
                lambda s=s, c=conns: ws.create_job(s.jtype, connections=c, params=s.params, title=s.title or None)
            )

        with_retry(lambda job=job: job.refresh())
        actual_params = job.model.spec.params.model_dump()
        diff = {pk: pv for pk, pv in s.params.items() if actual_params.get(pk) != pv}
        if diff:
            if callable(getattr(job, "set_params", None)):
                with_retry(lambda job=job, d=diff: job.set_params(d))
            else:
                for pk, pv in diff.items():
                    with_retry(lambda job=job, pk=pk, pv=pv: job.set_param(pk, pv))
        with_retry(lambda job=job: job.refresh())

        build_errors = list(getattr(job.model, "build_errors", None) or [])
        if build_errors:
            raise RuntimeError(f"Job {job.uid} ({s.jtype}) has build_errors before queue: {build_errors}")

        if s.interactive:
            with_retry(lambda job=job: job.queue())
        elif s.target_gpus and s.lane:
            lane_cfg = cfg.get_lane(s.lane)
            fallback_host = lane_cfg.ssh_host.split("@")[-1] if (lane_cfg and lane_cfg.ssh_host) else s.lane
            target_name = resolve_lane_target(cs, s.lane, fallback=fallback_host)
            with_retry(
                lambda job=job, h=target_name, g=s.target_gpus, ov=s.oversubscribe_gpus: job.queue(
                    target=h, gpus=g, oversubscribe_gpus=ov
                )
            )
        elif s.lane:
            with_retry(lambda job=job, ln=s.lane: job.queue(lane=ln))
        else:
            with_retry(lambda job=job: job.queue())

        with_retry(lambda job=job: job.refresh())
        alias_to_uid[s.alias] = job.uid
        created.append(
            {
                "alias": s.alias,
                "uid": job.uid,
                "type": s.jtype,
                "status": job.status,
                "lane": getattr(job.model, "queued_to_lane", s.lane),
                "interactive": s.interactive,
            }
        )

    return {
        "dry_run": False,
        "project": project_uid.upper(),
        "workspace": workspace_uid.upper(),
        "jobs": created,
    }


def _check_lane_allowed(cfg: CsctlConfig, lane: str | None) -> None:
    if lane and lane in cfg.scheduler.disabled_lanes:
        raise ValueError(f"Lane {lane!r} is disabled in scheduler.disabled_lanes.")


def project_init(cfg: CsctlConfig, project_uid: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Apply configured project default params (output_f16, compute_use_ssd)."""
    defs = cfg.defaults
    params = {"output_f16": defs.output_f16, "compute_use_ssd": defs.compute_use_ssd}
    if dry_run:
        return {"dry_run": True, "project": project_uid.upper(), "default_params": params}
    cs = connect_cryosparc(cfg.instance)
    proj = cs.find_project(project_uid.upper())
    for k, v in params.items():
        proj.set_default_param(k, v)
    proj.refresh()
    return {"dry_run": False, "project": project_uid.upper(), "default_params": params}


def build_preproc_specs(
    cfg: CsctlConfig,
    *,
    blob_paths: str | None = None,
    gainref_path: str | None = None,
    microscope: str | None = None,
    micrographs_ref: str | None = None,
    lane: str,
    num_gpus: int,
    until: str = "inspect",
    blob_diam_min: float | None = None,
    blob_diam_max: float | None = None,
    use_junk_mask: bool | None = None,
    use_denoiser: bool | None = None,
) -> list[JobSpec]:
    _check_lane_allowed(cfg, lane)
    d = cfg.defaults
    eff_junk = d.use_junk_detector if use_junk_mask is None else use_junk_mask
    eff_denoise = d.use_denoiser if use_denoiser is None else use_denoiser

    specs: list[JobSpec] = []
    if micrographs_ref:
        if blob_paths or gainref_path or microscope:
            raise ValueError(
                "Cannot combine micrographs_ref with blob_paths, gainref_path, or microscope."
            )
        mic_src: ConnValue = _parse_conn(micrographs_ref)
    else:
        if not blob_paths or not gainref_path or not microscope:
            raise ValueError(
                "Provide micrographs_ref, or provide blob_paths, gainref_path, and microscope."
            )
        preset = cfg.get_microscope(microscope)
        pm_params: dict[str, Any] = {
            "output_f16": d.output_f16,
            "compute_num_gpus": num_gpus,
        }
        _set_if(pm_params, "num_plots", d.num_plots)
        _set_if(pm_params, "output_fcrop_factor", d.output_fcrop_factor)

        specs.extend(
            [
                JobSpec(
                    alias="import",
                    jtype="import_movies",
                    params={
                        "blob_paths": blob_paths,
                        "gainref_path": gainref_path,
                        "psize_A": preset.psize_A,
                        "accel_kv": preset.accel_kv,
                        "cs_mm": preset.cs_mm,
                        "total_dose_e_per_A2": preset.total_dose_e_per_A2,
                    },
                    title=f"Import Movies ({microscope})",
                    lane=lane,
                ),
                JobSpec(
                    alias="patch_motion",
                    jtype="patch_motion_correction_multi",
                    connections={"movies": ("import", "imported_movies")},
                    params=pm_params,
                    title="Patch Motion Correction",
                    lane=lane,
                ),
            ]
        )
        mic_src = ("patch_motion", "micrographs")

    if eff_junk:
        specs.append(
            JobSpec(
                alias="junk",
                jtype="junk_detector_v1",
                connections={"exposures": mic_src},
                params={},
                title="Micrograph Junk Detector",
                lane=lane,
            )
        )
        ctf_src: ConnValue = ("junk", "exposures")
    else:
        ctf_src = mic_src

    ctf_params: dict[str, Any] = {"compute_num_gpus": num_gpus}
    _set_if(ctf_params, "num_plots", d.num_plots)
    if eff_junk:
        ctf_params["use_junk_masks"] = True
        _set_if(ctf_params, "junk_overlap_threshold", d.junk_overlap_threshold)

    specs.append(
        JobSpec(
            alias="patch_ctf",
            jtype="patch_ctf_estimation_multi",
            connections={"exposures": ctf_src},
            params=ctf_params,
            title="Patch CTF Estimation",
            lane=lane,
        )
    )
    if until == "ctf":
        return specs

    specs.append(
        JobSpec(
            alias="curate",
            jtype="curate_exposures_v2",
            connections={"exposures": ("patch_ctf", "exposures")},
            params={},
            title="Manually Curate Exposures",
            interactive=True,
        )
    )
    if eff_denoise:
        den_params: dict[str, Any] = {}
        _set_if(den_params, "compute_num_cpus", d.denoise_cpus)
        if eff_junk:
            den_params["use_junk_masks"] = True
        specs.append(
            JobSpec(
                alias="denoise",
                jtype="denoise_train",
                connections={"exposures": ("curate", "exposures_accepted")},
                params=den_params,
                title="Micrograph Denoiser",
                lane=lane,
            )
        )
        blob_mic_src: ConnRef = ("denoise", "exposures")
    else:
        blob_mic_src = ("curate", "exposures_accepted")

    blob_params: dict[str, Any] = {
        "diameter": d.blob_diam_min if blob_diam_min is None else blob_diam_min,
        "diameter_max": d.blob_diam_max if blob_diam_max is None else blob_diam_max,
        "min_distance": d.blob_min_dist,
    }
    if eff_denoise:
        blob_params["use_denoised"] = True
    _set_if(blob_params, "num_process", d.blob_num_process)
    _set_if(blob_params, "num_plot", d.num_plots)
    if eff_junk:
        blob_params["use_junk_masks"] = True

    specs.extend(
        [
            JobSpec(
                alias="blob_pick",
                jtype="blob_picker_gpu",
                connections={"micrographs": blob_mic_src},
                params=blob_params,
                title="Blob Picker",
                lane=lane,
            ),
            JobSpec(
                alias="inspect",
                jtype="inspect_picks_v2",
                connections={
                    "micrographs": ("blob_pick", "micrographs"),
                    "particles": ("blob_pick", "particles"),
                },
                params={},
                title="Inspect Particle Picks",
                interactive=True,
            ),
        ]
    )
    if until == "inspect":
        return specs

    ext_params: dict[str, Any] = {
        "box_size_pix": d.box_size_pix,
        "output_f16": d.output_f16,
    }
    _set_if(ext_params, "compute_num_cores", d.extract_cpus)
    _set_if(ext_params, "bin_size_pix", d.bin_size_pix)
    if eff_junk:
        ext_params["reject_junk_picks"] = True
        _set_if(ext_params, "min_dist", d.reject_junk_min_dist_A)

    ext_title = (
        f"Extract (box={d.box_size_pix}, bin={d.bin_size_pix})"
        if d.bin_size_pix is not None
        else f"Extract (box={d.box_size_pix})"
    )
    specs.append(
        JobSpec(
            alias="extract",
            jtype="extract_micrographs_cpu_parallel",
            connections={"micrographs": ("inspect", "micrographs"), "particles": ("inspect", "particles")},
            params=ext_params,
            title=ext_title,
            lane=lane,
        )
    )
    if until == "extract":
        return specs

    ab_params: dict[str, Any] = {
        "abinit_K": d.abinit_init_k,
        "compute_use_ssd": d.compute_use_ssd,
    }
    _set_if(ab_params, "abinit_num_init_iters", d.abinit_init_iters)
    _set_if(ab_params, "abinit_num_final_iters", d.abinit_final_iters)
    _set_if(ab_params, "abinit_minisize_init", d.abinit_init_minisize)
    _set_if(ab_params, "abinit_minisize", d.abinit_final_minisize)
    _set_if(ab_params, "abinit_class_anneal_beta", d.abinit_class_similarity)

    specs.append(
        JobSpec(
            alias="abinit_init",
            jtype="homo_abinit",
            connections={"particles": ("extract", "particles")},
            params=ab_params,
            title=f"Initial Ab-Initio (K={d.abinit_init_k})",
            lane=lane,
        )
    )
    return specs


def submit_preproc(
    cfg: CsctlConfig,
    project_uid: str,
    workspace_uid: str,
    *,
    data_dir: str | None = None,
    microscope: str | None = None,
    micrographs_ref: str | None = None,
    lane: str,
    num_gpus: int,
    until: str = "inspect",
    blob_paths: str | None = None,
    gainref_path: str | None = None,
    blob_diam_min: float | None = None,
    blob_diam_max: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    detected_meta: dict[str, Any] = {}
    if micrographs_ref:
        if data_dir or microscope or blob_paths or gainref_path:
            raise ValueError(
                "Cannot combine --micrographs with --data-dir, --microscope, --blob-paths, or --gainref."
            )
    else:
        if not data_dir or not microscope:
            raise ValueError("Provide --micrographs, or provide both --data-dir and --microscope.")
        preset = cfg.get_microscope(microscope)
        if not blob_paths or not gainref_path:
            try:
                ssh_lane = pick_ssh_lane(cfg.enabled_lanes() or cfg.lanes, data_path=data_dir, preferred=lane)
                det = _detect_movie_paths_remote(ssh_lane.ssh_host, data_dir, preset)
            except RuntimeError:
                cs = connect_cryosparc(cfg.instance, timeout=max(cfg.instance.timeout, 30))
                det = _detect_movie_paths_api(cs, data_dir, preset)
            detected_meta = det
            if not blob_paths:
                blob_paths = det["blob_paths"]
                if det.get("gain_leaks", 0) > 0:
                    raise RuntimeError(f"Detected glob {blob_paths!r} leaked {det['gain_leaks']} gain files!")
            if not gainref_path:
                cands = det.get("gain_candidates", [])
                if len(cands) == 1:
                    gainref_path = cands[0]
                else:
                    raise RuntimeError(
                        f"Cannot uniquely determine gain reference in {data_dir}. "
                        f"Found {len(cands)} candidates: {det.get('all_gain_candidates')}. Pass --gainref explicitly."
                    )

    specs = build_preproc_specs(
        cfg,
        blob_paths=blob_paths,
        gainref_path=gainref_path,
        microscope=microscope,
        micrographs_ref=micrographs_ref,
        lane=lane,
        num_gpus=num_gpus,
        until=until,
        blob_diam_min=blob_diam_min,
        blob_diam_max=blob_diam_max,
    )
    out = _execute_specs(cfg, project_uid, workspace_uid, specs, dry_run=dry_run)
    if detected_meta:
        out["detected_paths"] = detected_meta
    return out


def build_template_pick_specs(
    cfg: CsctlConfig,
    *,
    micrographs_ref: str,
    volume_ref: str | None,
    templates_ref: str | None,
    lane: str,
    diameter: float | None = None,
    use_junk_mask: bool | None = None,
    use_denoiser: bool | None = None,
    with_extract: bool = True,
) -> list[JobSpec]:
    _check_lane_allowed(cfg, lane)
    d = cfg.defaults
    eff_junk = d.use_junk_detector if use_junk_mask is None else use_junk_mask
    eff_denoise = d.use_denoiser if use_denoiser is None else use_denoiser
    eff_diam = diameter if diameter is not None else d.template_diam
    if eff_diam is None:
        raise ValueError("Provide --diameter or set defaults.template_diam in config.toml.")

    specs: list[JobSpec] = []
    if templates_ref:
        tpl_conn = parse_ref(templates_ref)
    elif volume_ref:
        specs.append(
            JobSpec(
                alias="templates",
                jtype="create_templates",
                connections={"volume": parse_ref(volume_ref)},
                params={},
                title="Create Templates",
                lane=lane,
            )
        )
        tpl_conn = ("templates", "templates")
    else:
        raise ValueError("Provide either --volume or --templates.")

    tp_params: dict[str, Any] = {
        "diameter": eff_diam,
        "use_ctf": d.template_use_ctf,
        "min_distance": d.template_min_dist,
    }
    if eff_denoise:
        tp_params["use_denoised"] = True
    _set_if(tp_params, "num_plot", d.num_plots)
    if eff_junk:
        tp_params["use_junk_masks"] = True

    specs.append(
        JobSpec(
            alias="tpl_pick",
            jtype="template_picker_gpu",
            connections={"templates": tpl_conn, "micrographs": _parse_conn(micrographs_ref)},
            params=tp_params,
            title="Template Picker",
            lane=lane,
        )
    )
    specs.append(
        JobSpec(
            alias="inspect",
            jtype="inspect_picks_v2",
            connections={"micrographs": ("tpl_pick", "micrographs"), "particles": ("tpl_pick", "particles")},
            params={},
            title="Inspect Template Picks",
            interactive=True,
        )
    )
    if with_extract:
        ext_params: dict[str, Any] = {
            "box_size_pix": d.box_size_pix,
            "output_f16": d.output_f16,
        }
        _set_if(ext_params, "compute_num_cores", d.extract_cpus)
        _set_if(ext_params, "bin_size_pix", d.bin_size_pix)
        if eff_junk:
            ext_params["reject_junk_picks"] = True
            _set_if(ext_params, "min_dist", d.reject_junk_min_dist_A)
        ext_title = (
            f"Extract (box={d.box_size_pix}, bin={d.bin_size_pix})"
            if d.bin_size_pix is not None
            else f"Extract (box={d.box_size_pix})"
        )
        specs.append(
            JobSpec(
                alias="extract",
                jtype="extract_micrographs_cpu_parallel",
                connections={"micrographs": ("inspect", "micrographs"), "particles": ("inspect", "particles")},
                params=ext_params,
                title=ext_title,
                lane=lane,
            )
        )
    return specs


def build_abinit_round_specs(
    cfg: CsctlConfig,
    *,
    particles_ref: str,
    total_particles: int,
    k_classes: int | None = None,
    init_res: float | None = None,
    max_res: float | None = None,
    radwn_step: float | None = None,
    num_splits: int | None = None,
    lane: str,
    no_split: bool = False,
    round_label: str = "Ab-Initio",
    clean_gpus: list[int] | None = None,
    box_pix: int | None = None,
    pack_per_gpu: int | None = None,
    no_pack: bool = False,
) -> list[JobSpec]:
    _check_lane_allowed(cfg, lane)
    d = cfg.defaults
    gs = cfg.gpu_sharing
    eff_k = int(d.abinit_init_k if k_classes is None else k_classes)
    eff_box = box_pix if box_pix is not None else d.bin_size_pix
    box_ok = (gs.max_box_pix <= 0) or (eff_box is not None and int(eff_box) <= gs.max_box_pix)
    max_per_gpu = max(1, int(gs.max_jobs_per_gpu if pack_per_gpu is None else pack_per_gpu))
    allow_pack = (
        gs.enabled
        and not no_pack
        and box_ok
        and "homo_abinit" in gs.allowed_job_types
    )

    specs: list[JobSpec] = []
    ab_params: dict[str, Any] = {
        "abinit_K": eff_k,
        "compute_use_ssd": d.compute_use_ssd,
    }
    _set_if(ab_params, "abinit_init_res", float(init_res) if init_res is not None else None)
    _set_if(ab_params, "abinit_max_res", float(max_res) if max_res is not None else None)
    _set_if(ab_params, "abinit_radwn_step", float(radwn_step) if radwn_step is not None else None)
    _set_if(ab_params, "abinit_num_init_iters", d.abinit_init_iters)
    _set_if(ab_params, "abinit_num_final_iters", d.abinit_final_iters)
    _set_if(ab_params, "abinit_minisize_init", d.abinit_init_minisize)
    _set_if(ab_params, "abinit_minisize", d.abinit_final_minisize)
    _set_if(ab_params, "abinit_class_anneal_beta", d.abinit_class_similarity)

    res_tag = ""
    if init_res is not None and max_res is not None:
        res_tag = f" {init_res}->{max_res}A"
    elif init_res is not None:
        res_tag = f" init={init_res}A"
    elif max_res is not None:
        res_tag = f" max={max_res}A"
    step_tag = f" step={radwn_step}" if radwn_step is not None else ""

    explicit_split = num_splits is not None and int(num_splits) > 1
    auto_split = d.abinit_batch_target_max > 0 and total_particles > d.abinit_batch_target_max
    if not no_split and (explicit_split or auto_split):
        if explicit_split:
            n_splits = int(num_splits)  # type: ignore[arg-type]
        else:
            n_splits = max(2, math.ceil(total_particles / d.abinit_batch_target_max))
            split_size = total_particles // n_splits
            while n_splits > 2 and d.abinit_batch_target_min > 0 and split_size < d.abinit_batch_target_min:
                n_splits -= 1
                split_size = total_particles // n_splits
        split_size = total_particles // n_splits if total_particles > 0 else 0
        remainder = total_particles - n_splits * split_size if total_particles > 0 else 0
        split_title = (
            f"Split Particles ({n_splits}x~{split_size // 1000}k, rem={remainder:,})"
            if total_particles > 0
            else f"Split Particles ({n_splits} parts)"
        )
        specs.append(
            JobSpec(
                alias="split",
                jtype="particle_sets",
                connections={"particles_A": _parse_conn(particles_ref)},
                params={
                    "set_operation": "split",
                    "set_split_num": n_splits,
                    "set_split_random": True,
                },
                title=split_title,
                lane=lane,
            )
        )
        for bi in range(n_splits):
            if bi == 0 and remainder > 0:
                conns: dict[str, ConnValue] = {"particles": [("split", "split_0"), ("split", "remainder")]}
                title = f"{round_label} B{bi} (+remainder {remainder:,}) K={eff_k}{res_tag}"
            else:
                conns = {"particles": ("split", f"split_{bi}")}
                title = f"{round_label} B{bi} K={eff_k}{res_tag}"

            tgt_gpus: list[int] | None = None
            if clean_gpus:
                if len(clean_gpus) >= n_splits:
                    tgt_gpus = [clean_gpus[bi]]
                elif allow_pack and bi < len(clean_gpus) * max_per_gpu:
                    tgt_gpus = [clean_gpus[bi % len(clean_gpus)]]

            specs.append(
                JobSpec(
                    alias=f"abinit_{bi}",
                    jtype="homo_abinit",
                    connections=conns,
                    params=dict(ab_params),
                    title=title,
                    lane=lane,
                    target_gpus=tgt_gpus,
                )
            )
    else:
        tgt_gpus = [clean_gpus[0]] if clean_gpus else None
        specs.append(
            JobSpec(
                alias="abinit_0",
                jtype="homo_abinit",
                connections={"particles": _parse_conn(particles_ref)},
                params=ab_params,
                title=f"{round_label} K={eff_k}{res_tag}{step_tag}",
                lane=lane,
                target_gpus=tgt_gpus,
            )
        )
    return specs


def submit_abinit_round(
    cfg: CsctlConfig,
    project_uid: str,
    workspace_uid: str,
    *,
    particles_ref: str,
    k_classes: int | None = None,
    init_res: float | None = None,
    max_res: float | None = None,
    radwn_step: float | None = None,
    num_splits: int | None = None,
    lane: str,
    total_particles: int | None = None,
    no_split: bool = False,
    round_label: str = "Ab-Initio",
    clean_gpus: list[int] | None = None,
    box_pix: int | None = None,
    pack_per_gpu: int | None = None,
    no_pack: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    if total_particles is None:
        if dry_run:
            total_particles = 0
        else:
            cs = connect_cryosparc(cfg.instance)
            total_particles = 0
            for juid, out_name in parse_refs(particles_ref):
                j = cs.find_job(project_uid.upper(), juid)
                out = j.model.spec.outputs.root.get(out_name)
                total_particles += int(getattr(out, "num_items", 0) or 0)

    specs = build_abinit_round_specs(
        cfg,
        particles_ref=particles_ref,
        total_particles=total_particles,
        k_classes=k_classes,
        init_res=init_res,
        max_res=max_res,
        radwn_step=radwn_step,
        num_splits=num_splits,
        lane=lane,
        no_split=no_split,
        round_label=round_label,
        clean_gpus=clean_gpus,
        box_pix=box_pix,
        pack_per_gpu=pack_per_gpu,
        no_pack=no_pack,
    )
    return _execute_specs(cfg, project_uid, workspace_uid, specs, dry_run=dry_run)


def build_reextract_specs(
    cfg: CsctlConfig,
    *,
    micrographs_ref: str,
    particles_ref: str,
    lane: str,
    box_size: int | None = None,
    dedup: bool = True,
    use_junk_mask: bool | None = None,
    recenter: bool = True,
) -> list[JobSpec]:
    _check_lane_allowed(cfg, lane)
    d = cfg.defaults
    eff_junk = d.use_junk_detector if use_junk_mask is None else use_junk_mask
    eff_box = d.box_size_pix if box_size is None else int(box_size)
    specs: list[JobSpec] = []
    if dedup:
        specs.append(
            JobSpec(
                alias="dedup",
                jtype="remove_duplicate_particles",
                connections={"particles": _parse_conn(particles_ref), "micrographs": _parse_conn(micrographs_ref)},
                params={"min_dist_A": d.dedup_min_dist_A},
                title=f"Remove Duplicates ({d.dedup_min_dist_A}A)",
                lane=lane,
            )
        )
        p_conn: ConnValue = ("dedup", "particles_kept")
    else:
        p_conn = _parse_conn(particles_ref)

    ext_params: dict[str, Any] = {
        "box_size_pix": eff_box,
        "output_f16": d.output_f16,
    }
    _set_if(ext_params, "compute_num_cores", d.extract_cpus)
    if eff_junk:
        ext_params["reject_junk_picks"] = True
        _set_if(ext_params, "min_dist", d.reject_junk_min_dist_A)
    if recenter:
        ext_params["do_recenter"] = True
        ext_params["update_alignments3D"] = True

    specs.append(
        JobSpec(
            alias="reextract",
            jtype="extract_micrographs_cpu_parallel",
            connections={"micrographs": _parse_conn(micrographs_ref), "particles": p_conn},
            params=ext_params,
            title=f"Re-extract (box={eff_box}{', recenter' if recenter else ''})",
            lane=lane,
        )
    )
    return specs


def build_class2d_specs(
    cfg: CsctlConfig,
    *,
    particles_ref: str,
    lane: str,
    preset: str | None = None,
    k_classes: int | None = None,
    max_res: float | None = None,
    num_gpus: int = 1,
) -> list[JobSpec]:
    _check_lane_allowed(cfg, lane)
    d = cfg.defaults
    params: dict[str, Any] = {
        "compute_use_ssd": d.compute_use_ssd,
        "compute_num_gpus": int(num_gpus),
    }
    if preset:
        if preset not in cfg.class2d_presets:
            raise ConfigError(
                f"Unknown class2d preset {preset!r}. Available in config.toml: {sorted(cfg.class2d_presets.keys())}"
            )
        params.update(dict(cfg.class2d_presets[preset]))
    _set_if(params, "class2D_K", int(k_classes) if k_classes is not None else None)
    _set_if(params, "class2D_max_res", float(max_res) if max_res is not None else None)
    return [
        JobSpec(
            alias="class2d",
            jtype="class_2D_new",
            connections={"particles": _parse_conn(particles_ref)},
            params=params,
            title=f"2D Classification ({preset})" if preset else "2D Classification",
            lane=lane,
        )
    ]


def build_nu_params(
    cfg: CsctlConfig,
    *,
    init_res: float | None = None,
    online_ctf: str = "none",
) -> dict[str, Any]:
    """Build Non-uniform Refinement parameters from config defaults and CLI overrides."""
    d = cfg.defaults
    params: dict[str, Any] = {"compute_use_ssd": d.compute_use_ssd}
    _set_if(params, "do_dynamic_mask", d.nu_do_dynamic_mask)
    _set_if(params, "refine_scale_min", d.nu_refine_scale_min)
    eff_res = float(init_res) if init_res is not None else (float(d.nu_init_res) if d.nu_init_res is not None else None)
    _set_if(params, "refine_res_init", eff_res)
    _set_if(params, "crg_do_anisomag", d.nu_online_anisomag)
    if online_ctf == "none":
        params["refine_ctf_global_refine"] = False
    elif online_ctf == "default":
        params.update(
            {
                "refine_ctf_global_refine": True,
                "crg_do_tilt": True,
                "crg_do_trefoil": True,
            }
        )
    elif online_ctf == "full":
        params.update(
            {
                "refine_ctf_global_refine": True,
                "crg_do_tilt": True,
                "crg_do_trefoil": True,
                "crg_do_spherical": True,
                "crg_do_tetrafoil": True,
            }
        )
    else:
        raise ValueError(f"Invalid online_ctf={online_ctf!r}; expected 'none', 'default', or 'full'.")
    return params


def build_nu_specs(
    cfg: CsctlConfig,
    *,
    particles_ref: str,
    volume_ref: str,
    lane: str,
    init_res: float | None = None,
    online_ctf: str = "none",
    title: str = "Non-uniform Refinement",
) -> list[JobSpec]:
    _check_lane_allowed(cfg, lane)
    return [
        JobSpec(
            alias="nu",
            jtype="nonuniform_refine_new",
            connections={"particles": _parse_conn(particles_ref), "volume": parse_ref(volume_ref)},
            params=build_nu_params(cfg, init_res=init_res, online_ctf=online_ctf),
            title=title,
            lane=lane,
        )
    ]


def build_rebalance_specs(
    cfg: CsctlConfig,
    *,
    nu_job: str,
    ref_volume: str,
    lane: str,
    reject_by: str | None = None,
    init_res: float | None = None,
    online_ctf: str = "none",
) -> list[JobSpec]:
    _check_lane_allowed(cfg, lane)
    nu_uid = nu_job.upper()
    rb_params: dict[str, Any] = {}
    eff_rej = reject_by if reject_by is not None else cfg.defaults.rebalance_reject_by
    _set_if(rb_params, "rebalance3D_reject_by", eff_rej)
    return [
        JobSpec(
            alias="rebalance",
            jtype="rebalance_3D",
            connections={"particles": (nu_uid, "particles")},
            params=rb_params,
            title=f"Rebalance Orientations ({nu_uid})",
            lane=lane,
        ),
        JobSpec(
            alias="nu_rebal",
            jtype="nonuniform_refine_new",
            connections={
                "particles": ("rebalance", "particles_rebalanced"),
                "volume": parse_ref(ref_volume),
            },
            params=build_nu_params(cfg, init_res=init_res, online_ctf=online_ctf),
            title=f"NU Refinement (post-Rebalance {nu_uid})",
            lane=lane,
        ),
    ]


def build_global_ctf_specs(
    cfg: CsctlConfig,
    *,
    nu_job: str,
    ref_volume: str,
    mode: str,
    lane: str,
    followup: str = "nu",
    mask_output: str | None = None,
    recon_bfactor: float | None = None,
) -> list[JobSpec]:
    _check_lane_allowed(cfg, lane)
    nu_uid = nu_job.upper()
    eff_mask = mask_output or cfg.defaults.downstream_mask_output or "mask"
    mask_slots = {"mask": [("mask", eff_mask)]} if eff_mask != "mask" else {}
    followup_res = cfg.defaults.nu_init_res_fast if cfg.defaults.nu_init_res_fast is not None else cfg.defaults.nu_init_res
    eff_bf = recon_bfactor if recon_bfactor is not None else cfg.defaults.recon_bfactor
    modes = ["anisomag", "full"] if mode == "both" else [mode]
    specs: list[JobSpec] = []
    for m in modes:
        if m == "anisomag":
            gparams = {
                "crg_do_tilt": False,
                "crg_do_trefoil": False,
                "crg_do_spherical": False,
                "crg_do_tetrafoil": False,
                "crg_do_anisomag": True,
                "compute_use_ssd": cfg.defaults.compute_use_ssd,
            }
            online_mode = "default"
        elif m == "full":
            gparams = {
                "crg_do_tilt": True,
                "crg_do_trefoil": True,
                "crg_do_spherical": True,
                "crg_do_tetrafoil": True,
                "crg_do_anisomag": True,
                "compute_use_ssd": cfg.defaults.compute_use_ssd,
            }
            online_mode = "full"
        else:
            raise ValueError(f"Unknown global-ctf mode {m!r}; expected 'anisomag', 'full', or 'both'.")

        alias_g = f"gctf_{m}"
        specs.append(
            JobSpec(
                alias=alias_g,
                jtype="ctf_refine_global",
                connections={
                    "particles": (nu_uid, "particles"),
                    "volume": (nu_uid, "volume"),
                    "mask": (nu_uid, eff_mask),
                },
                slots_override=dict(mask_slots),
                params=gparams,
                title=f"Global CTF ({m}, {nu_uid})",
                lane=lane,
            )
        )
        if followup == "nu":
            specs.append(
                JobSpec(
                    alias=f"nu_{m}",
                    jtype="nonuniform_refine_new",
                    connections={
                        "particles": (alias_g, "particles"),
                        "volume": parse_ref(ref_volume),
                    },
                    params=build_nu_params(
                        cfg,
                        init_res=followup_res,
                        online_ctf=online_mode,
                    ),
                    title=f"NU Refinement (post-GlobalCTF {m})",
                    lane=lane,
                )
            )
        elif followup == "recon":
            rparams: dict[str, Any] = {"compute_use_ssd": cfg.defaults.compute_use_ssd}
            _set_if(rparams, "refine_override_filter_bfactor", float(eff_bf) if eff_bf is not None else None)
            specs.append(
                JobSpec(
                    alias=f"recon_{m}",
                    jtype="homo_reconstruct",
                    connections={
                        "particles": (alias_g, "particles"),
                        "mask": (nu_uid, eff_mask),
                    },
                    slots_override=dict(mask_slots),
                    params=rparams,
                    title=f"Homogeneous Recon (post-GlobalCTF {m})",
                    lane=lane,
                )
            )
    return specs


def build_exp_split_specs(cfg: CsctlConfig, *, exposures_ref: str, lane: str) -> list[JobSpec]:
    _check_lane_allowed(cfg, lane)
    return [
        JobSpec(
            alias="exp_split",
            jtype="exposure_groups",
            connections={"exposure": parse_ref(exposures_ref)},
            params={
                "input_selection": "exposure",
                "set_operation": "info_only",
                "split_outputs": True,
            },
            title="Split Exposures by Exposure Group",
            lane=lane,
        )
    ]


def parse_rbmc_hyperparams(texts: list[str]) -> tuple[float, float, float]:
    """Parse fitted h1 (spatial prior), h2 (spatial corr dist), h3 (accel prior) from RBMC logs."""
    joined = "\n".join(texts)
    # Pattern 1: CryoSPARC v4/v5 "Best hyperparameters: ... spatial prior ... dist ... accel"
    m_all = re.search(
        r"spatial\s+prior[^\d\-]*([0-9.eE+\-]+).*?"
        r"(?:spatial\s+)?corr(?:elation)?\s+dist(?:ance)?[^\d\-]*([0-9.eE+\-]+).*?"
        r"accel(?:eration)?\s+prior[^\d\-]*([0-9.eE+\-]+)",
        joined,
        re.I | re.S,
    )
    if m_all:
        return float(m_all.group(1)), float(m_all.group(2)), float(m_all.group(3))

    # Pattern 2: tuple/dict style h1=..., h2=..., h3=...
    m_h = re.search(
        r"h1\s*[:=]\s*([0-9.eE+\-]+).*?h2\s*[:=]\s*([0-9.eE+\-]+).*?h3\s*[:=]\s*([0-9.eE+\-]+)",
        joined,
        re.I | re.S,
    )
    if m_h:
        return float(m_h.group(1)), float(m_h.group(2)), float(m_h.group(3))

    # Pattern 3: CryoSPARC v5 "Final parameter values" / "hyperparameters" table line (3 numbers on one line)
    m_tab = re.search(
        r"Optimal\s+hyperparameters[:\s]+\[?\s*([0-9.eE+\-]+)[,\s]+([0-9.eE+\-]+)[,\s]+([0-9.eE+\-]+)",
        joined,
        re.I,
    )
    if m_tab:
        return float(m_tab.group(1)), float(m_tab.group(2)), float(m_tab.group(3))

    raise RuntimeError(
        "Could not auto-parse RBMC h1/h2/h3 from event logs. "
        "Pass --h1, --h2, --h3 explicitly."
    )


def build_rbmc_specs(
    cfg: CsctlConfig,
    *,
    micrographs_ref: str,
    nu_job: str,
    lane: str,
    num_gpus: int,
    max_stage: int | None = None,
    hyperparams_from: str | None = None,
    h1: float | None = None,
    h2: float | None = None,
    h3: float | None = None,
    h1_scale: float = 1.0,
    box_size: int | None = None,
    mem_cache_gb: float | None = None,
    mask_output: str | None = None,
    use_junk_mask: bool | None = None,
    title: str | None = None,
) -> list[JobSpec]:
    _check_lane_allowed(cfg, lane)
    d = cfg.defaults
    nu_uid = nu_job.upper()
    eff_mask = mask_output or d.downstream_mask_output or "mask"
    eff_junk = d.use_junk_detector if use_junk_mask is None else use_junk_mask
    eff_box = d.box_size_pix if box_size is None else int(box_size)
    cache_gb = mem_cache_gb if mem_cache_gb is not None else d.rbmc_mem_cache_gb

    conns: dict[str, ConnValue] = {
        "micrograph": parse_ref(micrographs_ref),
        "particles_0": (nu_uid, "particles"),
        "volume_0": (nu_uid, "volume"),
        "mask_0": (nu_uid, eff_mask),
    }
    if hyperparams_from:
        conns["hyperparameters"] = (
            parse_ref(hyperparams_from)
            if ":" in hyperparams_from
            else (hyperparams_from.upper(), "hyperparameters")
        )
    slots = {"mask_0": [("mask", eff_mask)]} if eff_mask != "mask" else {}

    params: dict[str, Any] = {
        "fcrop_box_size": eff_box,
        "output_f16": d.output_f16,
        "compute_num_gpus": int(num_gpus),
    }
    _set_if(params, "max_processing_stage", int(max_stage) if max_stage is not None else None)
    _set_if(params, "mem_cache_sz", float(cache_gb) if cache_gb is not None else None)
    if eff_junk:
        params["reject_junk_picks"] = True
        _set_if(params, "min_dist", d.reject_junk_min_dist_A)
    _set_if(params, "override_h1", float(h1) * float(h1_scale) if h1 is not None else None)
    _set_if(params, "override_h2", float(h2) if h2 is not None else None)
    _set_if(params, "override_h3", float(h3) if h3 is not None else None)

    stage_tag = f", max_stage={max_stage}" if max_stage is not None else ""
    return [
        JobSpec(
            alias="rbmc",
            jtype="reference_motion_correction",
            connections=conns,
            slots_override=slots,
            params=params,
            title=title or f"Reference Based Motion Correction ({nu_uid}{stage_tag})",
            lane=lane,
        )
    ]


def submit_rbmc(
    cfg: CsctlConfig,
    project_uid: str,
    workspace_uid: str,
    *,
    micrographs_ref: str,
    nu_job: str,
    lane: str,
    num_gpus: int,
    max_stage: int | None = None,
    hyperparams_from: str | None = None,
    read_hyperparams: str | None = None,
    h1: float | None = None,
    h2: float | None = None,
    h3: float | None = None,
    h1_scale: float = 1.0,
    box_size: int | None = None,
    mem_cache_gb: float | None = None,
    mask_output: str | None = None,
    use_junk_mask: bool | None = None,
    title: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if read_hyperparams and (h1 is None or h2 is None or h3 is None):
        cs = connect_cryosparc(cfg.instance)
        evs = cs.api.jobs.get_event_logs(project_uid.upper(), read_hyperparams.upper())
        texts = [str(getattr(e, "text", "") or "") for e in evs]
        ph1, ph2, ph3 = parse_rbmc_hyperparams(texts)
        h1 = ph1 if h1 is None else h1
        h2 = ph2 if h2 is None else h2
        h3 = ph3 if h3 is None else h3

    specs = build_rbmc_specs(
        cfg,
        micrographs_ref=micrographs_ref,
        nu_job=nu_job,
        lane=lane,
        num_gpus=num_gpus,
        max_stage=max_stage,
        hyperparams_from=hyperparams_from,
        h1=h1,
        h2=h2,
        h3=h3,
        h1_scale=h1_scale,
        box_size=box_size,
        mem_cache_gb=mem_cache_gb,
        mask_output=mask_output,
        use_junk_mask=use_junk_mask,
        title=title,
    )
    out = _execute_specs(cfg, project_uid, workspace_uid, specs, dry_run=dry_run)
    if h1 is not None or h2 is not None or h3 is not None:
        out["hyperparams"] = {
            "h1": h1,
            "h2": h2,
            "h3": h3,
            "h1_effective": float(h1) * float(h1_scale) if h1 is not None else None,
        }
    return out


def build_local_specs(
    cfg: CsctlConfig,
    *,
    nu_job: str,
    mask_ref: str,
    lane: str,
    mask_in_type: str = "mask",
    threshold: float | None = None,
    dilation: float | None = None,
    pad: float | None = None,
    rot_extent: float | None = None,
    shift_extent: float | None = None,
    init_res: float | None = None,
    skip_voltools: bool = False,
) -> list[JobSpec]:
    _check_lane_allowed(cfg, lane)
    d = cfg.defaults
    nu_uid = nu_job.upper()
    specs: list[JobSpec] = []
    if skip_voltools:
        mask_conn = parse_ref(mask_ref)
    else:
        in_slot = "mask" if mask_in_type == "mask" else "volume"
        vt_params: dict[str, Any] = {
            "volume_in_type": mask_in_type,
            "volume_out_type": "mask",
        }
        _set_if(vt_params, "fill_holes", d.voltools_fill_holes)
        eff_dil = dilation if dilation is not None else d.voltools_dilation
        eff_pad = pad if pad is not None else d.voltools_pad
        _set_if(vt_params, "dilator", float(eff_dil) if eff_dil is not None else None)
        _set_if(vt_params, "pad", float(eff_pad) if eff_pad is not None else None)
        _set_if(vt_params, "threshold", float(threshold) if threshold is not None else None)
        specs.append(
            JobSpec(
                alias="voltools",
                jtype="volume_tools",
                connections={in_slot: parse_ref(mask_ref)},
                params=vt_params,
                title=f"Volume Tools ({mask_ref})",
                lane=lane,
            )
        )
        mask_conn = ("voltools", "mask")

    lr_params: dict[str, Any] = {"compute_use_ssd": d.compute_use_ssd}
    _set_if(lr_params, "use_alignment_prior", d.local_use_prior)
    eff_rot = rot_extent if rot_extent is not None else d.local_rot_extent
    eff_sh = shift_extent if shift_extent is not None else d.local_shift_extent
    eff_res = init_res if init_res is not None else d.local_init_res
    _set_if(lr_params, "init_r_extent", float(eff_rot) if eff_rot is not None else None)
    _set_if(lr_params, "init_s_extent", float(eff_sh) if eff_sh is not None else None)
    _set_if(lr_params, "reinitialize_rs", d.local_recenter)
    _set_if(lr_params, "reinitialize_ss", d.local_recenter)
    _set_if(lr_params, "half_map_init", d.local_half_map_init)
    _set_if(lr_params, "refine_res_init", float(eff_res) if eff_res is not None else None)

    specs.append(
        JobSpec(
            alias="local_refine",
            jtype="new_local_refine",
            connections={
                "particles": (nu_uid, "particles"),
                "volume": (nu_uid, "volume"),
                "mask": mask_conn,
            },
            params=lr_params,
            title=f"Local Refinement ({nu_uid})",
            lane=lane,
        )
    )
    return specs


def parse_kv(spec: str) -> tuple[str, str]:
    """Split a key=value string on the first '='."""
    if "=" not in spec:
        raise ValueError(f"Expected KEY=VALUE format, got {spec!r}")
    k, v = spec.split("=", 1)
    k = k.strip()
    if not k:
        raise ValueError(f"Empty key in {spec!r}")
    return k, v.strip()


def parse_param_value(raw: str) -> Any:
    """Parse booleans, null, numbers, and JSON lists/dicts; fallback to plain string."""
    s = raw.strip()
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none"):
        return None
    if s and (s[0] in "[-0123456789{\"" or s == "0"):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            pass
    return s


def build_generic_job_specs(
    cfg: CsctlConfig,
    *,
    job_type: str,
    inputs: list[str] | tuple[str, ...] = (),
    slots: list[str] | tuple[str, ...] = (),
    params: list[str] | tuple[str, ...] = (),
    lane: str | None = None,
    target_gpus: list[int] | None = None,
    oversubscribe_gpus: bool = False,
    interactive: bool = False,
    title: str = "",
) -> list[JobSpec]:
    """Build a single JobSpec for any registered CryoSPARC job type."""
    _check_lane_allowed(cfg, lane)
    conns: dict[str, ConnValue] = {}
    for item in inputs:
        slot_name, ref_str = parse_kv(item)
        refs = parse_refs(ref_str)
        if slot_name in conns:
            existing = conns[slot_name]
            merged = list(existing) if isinstance(existing, list) else [existing]
            merged.extend(refs)
            conns[slot_name] = merged
        else:
            conns[slot_name] = refs[0] if len(refs) == 1 else refs

    slots_override: dict[str, list[tuple[str, str]]] = {}
    for item in slots:
        slot_name, map_str = parse_kv(item)
        if ":" not in map_str:
            raise ValueError(f"Expected SLOT=IN_RESULT:OUT_RESULT, got {item!r}")
        in_res, out_res = map_str.split(":", 1)
        slots_override.setdefault(slot_name, []).append((in_res.strip(), out_res.strip()))

    parsed_params: dict[str, Any] = {}
    for item in params:
        pk, pv = parse_kv(item)
        parsed_params[pk] = parse_param_value(pv)

    return [
        JobSpec(
            alias="job",
            jtype=job_type,
            connections=conns,
            slots_override=slots_override,
            params=parsed_params,
            title=title or job_type,
            interactive=interactive,
            lane=lane,
            target_gpus=target_gpus,
            oversubscribe_gpus=oversubscribe_gpus,
        )
    ]
