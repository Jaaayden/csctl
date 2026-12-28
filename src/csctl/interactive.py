"""Interactive job helpers for Curate Exposures v2 and Inspect Particle Picks v2."""

from __future__ import annotations

import json
import os
import shlex
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np

from csctl.client import connect_cryosparc, pick_ssh_lane, resolve_remote_python, scp_from, ssh_run
from csctl.config import CsctlConfig


def _stats_for_array(arr: np.ndarray, *, extended: bool = False) -> dict[str, Any]:
    a = np.asarray(arr, dtype=float)
    valid = a[np.isfinite(a)]
    if valid.size == 0:
        return {"n": 0, "nan": int(a.size)}
    s = np.sort(valid)
    if extended:
        pct_points = [0, 0.5, 1, 5, 10, 25, 50, 75, 80, 85, 90, 95, 98, 99, 99.5, 100]
        pcts = np.percentile(valid, pct_points)
        return {
            "n": int(valid.size),
            "nan": int(a.size - valid.size),
            "min": round(float(pcts[0]), 4),
            "p0.5": round(float(pcts[1]), 4),
            "p1": round(float(pcts[2]), 4),
            "p5": round(float(pcts[3]), 4),
            "p10": round(float(pcts[4]), 4),
            "p25": round(float(pcts[5]), 4),
            "p50": round(float(pcts[6]), 4),
            "p75": round(float(pcts[7]), 4),
            "p80": round(float(pcts[8]), 4),
            "p85": round(float(pcts[9]), 4),
            "p90": round(float(pcts[10]), 4),
            "p95": round(float(pcts[11]), 4),
            "p98": round(float(pcts[12]), 4),
            "p99": round(float(pcts[13]), 4),
            "p99.5": round(float(pcts[14]), 4),
            "max": round(float(pcts[15]), 4),
            "lowest_8": [round(float(x), 4) for x in s[:8]],
            "highest_8": [round(float(x), 4) for x in s[-8:]],
        }
    pcts = np.percentile(valid, [0, 0.5, 1, 5, 50, 95, 99, 99.5, 100])
    return {
        "n": int(valid.size),
        "nan": int(a.size - valid.size),
        "min": round(float(pcts[0]), 4),
        "p0.5": round(float(pcts[1]), 4),
        "p1": round(float(pcts[2]), 4),
        "p5": round(float(pcts[3]), 4),
        "p50": round(float(pcts[4]), 4),
        "p95": round(float(pcts[5]), 4),
        "p99": round(float(pcts[6]), 4),
        "p99.5": round(float(pcts[7]), 4),
        "max": round(float(pcts[8]), 4),
        "lowest_8": [round(float(x), 4) for x in s[:8]],
        "highest_8": [round(float(x), 4) for x in s[-8:]],
    }


def _sample_even_indices(
    order: np.ndarray,
    count: int,
    *,
    low: float = 0.0,
    high: float = 1.0,
) -> list[int]:
    """Select up to `count` unique indices evenly spaced along `order` within [low, high]."""
    total = int(len(order))
    if total == 0 or count <= 0:
        return []
    k = min(int(count), total)
    if k == 1:
        positions = [int(round(0.5 * (low + high) * (total - 1)))]
    else:
        positions = [int(round(x)) for x in np.linspace(low * (total - 1), high * (total - 1), k)]
    seen: set[int] = set()
    selected: list[int] = []
    for pos in positions:
        idx = int(order[pos])
        if idx not in seen:
            seen.add(idx)
            selected.append(idx)
    return selected


def _clean_round_threshold(val: float, span: float) -> float:
    """Round a threshold value to a clean step proportional to the distribution span."""
    s = abs(float(span))
    if s >= 2000:
        step = 50.0
    elif s >= 500:
        step = 10.0
    elif s >= 100:
        step = 5.0
    elif s >= 20:
        step = 1.0
    elif s >= 5:
        step = 0.5
    elif s >= 1:
        return round(float(val), 1)
    elif s >= 0.1:
        return round(float(val), 2)
    else:
        return round(float(val), 4)
    return round(round(float(val) / step) * step, 4)


def derive_candidate_thresholds(
    power_vals: np.ndarray,
    *,
    ncc_min: float = 0.3,
    power_mins: list[float] | None = None,
    power_max: float | None = None,
) -> list[tuple[float, float, float]]:
    """Derive candidate (ncc_min, power_min, power_max) tuples from calibrated power values."""
    arr = np.asarray(power_vals, dtype=float)
    valid = arr[np.isfinite(arr)]

    if valid.size == 0:
        pmins = [float(x) for x in power_mins] if power_mins else [0.0]
        pmax = float(power_max) if power_max is not None else max(100.0, max(pmins) + 10.0)
        return [(float(ncc_min), pm, pmax) for pm in pmins]

    pmin_val, p1, p25, p50, p75, p90, p95, p99, p995, pmax_val = np.percentile(
        valid, [0, 1, 25, 50, 75, 90, 95, 99, 99.5, 100]
    )
    span = max(float(p99 - p1), float(pmax_val - pmin_val), 1e-6)

    if power_max is not None:
        resolved_pmax = float(power_max)
    else:
        if p995 > 0 and p99 > 0:
            raw_max = max(float(p995) * 1.2, float(p99) * 1.5)
        else:
            raw_max = float(pmax_val) + 0.2 * span
        resolved_pmax = _clean_round_threshold(raw_max, span)
        if resolved_pmax < float(p995):
            resolved_pmax = round(max(raw_max, float(pmax_val)), 4)

    if power_mins is not None and len(power_mins) > 0:
        resolved_pmins = [float(x) for x in power_mins]
    else:
        raw_pmins = [float(p50), float(p75), float(p90)]
        cleaned: list[float] = []
        for v in raw_pmins:
            cv = _clean_round_threshold(v, span)
            if cv not in cleaned:
                cleaned.append(cv)
        if len(cleaned) < 3 and pmax_val > pmin_val:
            cleaned = []
            for v in raw_pmins:
                rv = round(v, 4)
                if rv not in cleaned:
                    cleaned.append(rv)
        if len(cleaned) < 3 and p95 > p25:
            cleaned = []
            for v in np.linspace(float(p25), float(p95), 3):
                rv = round(float(v), 4)
                if rv not in cleaned:
                    cleaned.append(rv)
        resolved_pmins = cleaned if cleaned else [round(float(p50), 4)]

    if power_max is None and resolved_pmins and resolved_pmax <= max(resolved_pmins):
        resolved_pmax = round(max(resolved_pmins) + max(0.2 * span, 1.0), 4)

    return [(float(ncc_min), pm, resolved_pmax) for pm in resolved_pmins]


def compute_threshold_estimates(
    ncc_vals: np.ndarray,
    power_vals: np.ndarray,
    candidates: list[tuple[float, float, float]],
    *,
    n_mics_sampled: int,
    n_mics_total: int,
) -> list[dict[str, Any]]:
    """Compute kept fraction and estimated total/per-micrograph picks for each threshold candidate."""
    ncc = np.asarray(ncc_vals, dtype=float)
    pwr = np.asarray(power_vals, dtype=float)
    valid = np.isfinite(ncc) & np.isfinite(pwr)
    ncc = ncc[valid]
    pwr = pwr[valid]
    total_sample = int(ncc.size)
    denom_mics = max(0, int(n_mics_sampled))

    estimates: list[dict[str, Any]] = []
    for ncc_min, pmin, pmax in candidates:
        if total_sample > 0:
            kept = int(((ncc >= ncc_min) & (pwr >= pmin) & (pwr <= pmax)).sum())
            kept_pct = round(kept / total_sample * 100.0, 2)
        else:
            kept = 0
            kept_pct = 0.0
        if denom_mics > 0:
            per_mic = kept / denom_mics
            est_per_mic = round(per_mic, 1)
            est_total = int(round(per_mic * max(0, int(n_mics_total))))
        else:
            est_per_mic = 0.0
            est_total = 0
        estimates.append(
            {
                "ncc_min": float(ncc_min),
                "power_min": float(pmin),
                "power_max": float(pmax),
                "kept_in_sample": kept,
                "total_in_sample": total_sample,
                "kept_pct": kept_pct,
                "estimated_picks_per_mic": est_per_mic,
                "estimated_total_picks": est_total,
            }
        )
    return estimates


def _build_inspect_render_script(
    remote_tmp_json: str,
    remote_tmp_jpg: str,
    remote_tmp_grid_jpg: str,
) -> str:
    """Build remote Python script to render inspect montage and multi-threshold comparison grid."""
    return f"""
import json, os, struct, numpy as np, matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Circle
from PIL import Image

def read_mrc_2d(path):
    with open(path, "rb") as f:
        hdr = f.read(1024)
        nx, ny, nz, mode = struct.unpack("<4i", hdr[:16])
        nsymbt = struct.unpack("<i", hdr[92:96])[0]
        f.seek(1024 + nsymbt)
        dtype = {{0: np.int8, 1: np.int16, 2: np.float32, 6: np.uint16, 12: np.float16}}[mode]
        arr = np.fromfile(f, dtype=dtype, count=nx*ny).reshape((ny, nx)).astype(np.float32)
    return arr

def save_compact_jpeg(fig, out_jpg, max_width, quality=85):
    png_tmp = out_jpg + ".png"
    fig.savefig(png_tmp, bbox_inches="tight")
    plt.close(fig)
    im = Image.open(png_tmp).convert("RGB")
    if im.width > max_width:
        nh = int(im.height * max_width / im.width)
        im = im.resize((max_width, nh), Image.LANCZOS)
    im.save(out_jpg, "JPEG", quality=quality, optimize=True)
    os.unlink(png_tmp)
    return os.path.getsize(out_jpg)

with open({remote_tmp_json!r}) as f:
    payload = json.load(f)

items = payload.get("mics", [])
candidates = payload.get("candidates", [])

loaded = []
for it in items:
    img = read_mrc_2d(it["dpath"])
    ny, nx = img.shape
    lo, hi = np.percentile(img, [1, 99])
    b = 4
    img_b = img[:(ny//b)*b, :(nx//b)*b].reshape(ny//b, b, nx//b, b).mean(axis=(1,3))
    picks = np.array(it["picks"], dtype=float)
    if picks.size == 0:
        picks = np.zeros((0, 4), dtype=float)
    loaded.append({{
        "label": it["label"],
        "ny": ny,
        "nx": nx,
        "lo": lo,
        "hi": hi,
        "img_b": img_b,
        "picks": picks,
    }})

# 1. Existing inspect montage (micrographs + 2D Power vs NCC histograms)
n = max(1, len(loaded))
fig, axes = plt.subplots(2, n, figsize=(5.2*n, 8.8), dpi=115, squeeze=False)
for col, it in enumerate(loaded):
    nx, ny = it["nx"], it["ny"]
    picks = it["picks"]
    xs, ys, ncc, pwr = picks[:,0]*nx, picks[:,1]*ny, picks[:,2], picks[:,3]
    ax = axes[0, col]
    ax.imshow(it["img_b"], cmap="gray", vmin=it["lo"], vmax=it["hi"], origin="lower", extent=[0, nx, 0, ny])
    if len(picks) > 0:
        hi_p = pwr >= np.percentile(pwr, 95)
        lo_p = pwr <= np.percentile(pwr, 5)
        mid = (~hi_p) & (~lo_p)
        r = max(20.0, min(nx, ny) * 0.015)
        for x, y in zip(xs[mid], ys[mid]):
            ax.add_patch(Circle((x, y), r, fill=False, edgecolor="lime", linewidth=0.5, alpha=0.5))
        for x, y in zip(xs[hi_p], ys[hi_p]):
            ax.add_patch(Circle((x, y), r, fill=False, edgecolor="red", linewidth=0.9, alpha=0.9))
        for x, y in zip(xs[lo_p], ys[lo_p]):
            ax.add_patch(Circle((x, y), r, fill=False, edgecolor="cyan", linewidth=0.7, alpha=0.8))
    ax.set_title(f"{{it['label']}} (N={{len(picks)}})", fontsize=9)
    ax.set_xticks([]); ax.set_yticks([])

    ax2 = axes[1, col]
    if len(picks) > 0:
        ax2.hist2d(pwr, ncc, bins=45, cmap="viridis")
    ax2.set_xlabel("Local Power", fontsize=8)
    ax2.set_ylabel("NCC", fontsize=8)
    ax2.set_title("Power (cyan<=p5, red>=p95)", fontsize=8)

plt.tight_layout()
sz1 = save_compact_jpeg(fig, {remote_tmp_jpg!r}, max_width=1600, quality=85)

# 2. Multi-threshold overlay comparison grid (rows = candidate thresholds, cols = micrographs)
nrows = max(1, len(candidates))
ncols = max(1, len(loaded))
fig2, axes2 = plt.subplots(nrows, ncols, figsize=(4.8*ncols, 4.4*nrows), dpi=115, squeeze=False)
for row, cand in enumerate(candidates):
    c_ncc = float(cand["ncc_min"])
    c_pmin = float(cand["power_min"])
    c_pmax = float(cand["power_max"])
    for col, it in enumerate(loaded):
        nx, ny = it["nx"], it["ny"]
        picks = it["picks"]
        ax = axes2[row, col]
        ax.imshow(it["img_b"], cmap="gray", vmin=it["lo"], vmax=it["hi"], origin="lower", extent=[0, nx, 0, ny])
        tot = len(picks)
        if tot > 0:
            xs, ys, ncc, pwr = picks[:,0]*nx, picks[:,1]*ny, picks[:,2], picks[:,3]
            mask = (ncc >= c_ncc) & (pwr >= c_pmin) & (pwr <= c_pmax)
            kept = int(mask.sum())
            r = max(20.0, min(nx, ny) * 0.015)
            for x, y in zip(xs[mask], ys[mask]):
                ax.add_patch(Circle((x, y), r, fill=False, edgecolor="lime", linewidth=0.65, alpha=0.75))
        else:
            kept = 0
        ax.set_title(
            f"{{it['label']}} | ncc>={{c_ncc:g}} pwr=[{{c_pmin:g}},{{c_pmax:g}}] | {{kept}}/{{tot}}",
            fontsize=8,
        )
        ax.set_xticks([]); ax.set_yticks([])

plt.tight_layout()
sz2 = save_compact_jpeg(fig2, {remote_tmp_grid_jpg!r}, max_width=1800, quality=85)
print(json.dumps({{"montage_bytes": sz1, "grid_bytes": sz2}}))
"""


def curate_summary(cfg: CsctlConfig, project_uid: str, job_uid: str) -> dict[str, Any]:
    """Summarize waiting curate_exposures_v2 job fields, counts, and upstream percentiles."""
    project_uid, job_uid = project_uid.upper(), job_uid.upper()
    cs = connect_cryosparc(cfg.instance, timeout=max(cfg.instance.timeout, 30))
    j = cs.find_job(project_uid, job_uid)

    counts: dict[str, Any] = {}
    fields_summary: list[dict[str, Any]] = []
    if j.status == "waiting":
        counts = j.interact("get_counts", timeout=30)
        fresp = j.interact("get_fields_and_thresholds", timeout=30)
        for f in fresp.get("fields", []):
            fields_summary.append(
                {k: v for k, v in f.items() if not (isinstance(v, list) and len(v) > 10)}
            )

    # Load upstream exposures dataset
    conns = j.model.spec.inputs.root.get("exposures").connections
    if not conns:
        raise RuntimeError(f"{project_uid}-{job_uid} has no connected 'exposures' input.")
    up_j = cs.find_job(project_uid, conns[0].job_uid)
    dset = up_j.load_output(conns[0].output)

    metrics: dict[str, Any] = {}
    key_fields = {
        "ctf_fit_to_A": "ctf/ctf_fit_to_A",
        "ctf_fit_to_A_alt": "ctf_stats/ctf_fit_to_A",
        "ice_thickness_rel": "ctf_stats/ice_thickness_rel",
        "motion_total_pix": "rigid_motion/motion_total_pix",
        "motion_curvature": "rigid_motion/motion_curvature",
        "avg_intensity": "background_blob/avg_intensity",
    }
    for label, col in key_fields.items():
        if col in dset:
            metrics[label.replace("_alt", "")] = _stats_for_array(dset[col])
    if "ctf/df1_A" in dset and "ctf/df2_A" in dset:
        df1 = np.asarray(dset["ctf/df1_A"], dtype=float)
        df2 = np.asarray(dset["ctf/df2_A"], dtype=float)
        metrics["defocus_avg_A"] = _stats_for_array(0.5 * (df1 + df2))
        metrics["astigmatism_A"] = _stats_for_array(np.abs(df1 - df2))
    if "ctf/df_tilt_normal" in dset:
        tilt_n = np.asarray(dset["ctf/df_tilt_normal"], dtype=float)
        if tilt_n.ndim == 2 and tilt_n.shape[1] >= 3:
            ang = np.degrees(np.arccos(np.clip(np.abs(tilt_n[:, 2]), 0.0, 1.0)))
            metrics["df_tilt_angle_deg"] = _stats_for_array(ang)
    if "ctf_fit_to_A" in metrics and cfg.defaults.curate_ctf_max_A is not None:
        arr = np.asarray(
            dset["ctf/ctf_fit_to_A"] if "ctf/ctf_fit_to_A" in dset else dset["ctf_stats/ctf_fit_to_A"],
            dtype=float,
        )
        thr = cfg.defaults.curate_ctf_max_A
        over = int((arr > thr).sum())
        metrics["ctf_above_cutoff"] = {"cutoff_A": thr, "count": over, "pct": round(over / max(1, len(arr)) * 100, 2)}

    return {
        "project": project_uid,
        "job": job_uid,
        "status": j.status,
        "upstream": f"{conns[0].job_uid}:{conns[0].output}",
        "counts": counts,
        "fields": fields_summary,
        "metrics": metrics,
    }


def curate_apply(
    cfg: CsctlConfig,
    project_uid: str,
    job_uid: str,
    thresholds: list[tuple[str, float, float]],
    *,
    max_reject_pct: float | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Apply thresholds to waiting curate_exposures_v2, save outputs, and exit interactive."""
    project_uid, job_uid = project_uid.upper(), job_uid.upper()
    limit = cfg.defaults.curate_max_reject_pct if max_reject_pct is None else max_reject_pct
    cs = connect_cryosparc(cfg.instance, timeout=max(cfg.instance.timeout, 30))
    j = cs.find_job(project_uid, job_uid)
    if j.status != "waiting":
        raise RuntimeError(f"Expected {project_uid}-{job_uid} status 'waiting', got {j.status!r}.")

    for fname, lo, hi in thresholds:
        j.interact("set_threshold", {"field_name": fname, "min": float(lo), "max": float(hi)}, timeout=30)

    counts = j.interact("get_counts", timeout=30)
    total = int(counts.get("total", 0))
    rejected = int(counts.get("total_rejected", 0)) + int(counts.get("total_manual_rejected", 0))
    rej_pct = (rejected / total * 100.0) if total > 0 else 100.0

    if rej_pct > limit and not force:
        return {
            "applied": False,
            "reason": "rejection_ratio_exceeded",
            "project": project_uid,
            "job": job_uid,
            "rejected": rejected,
            "total": total,
            "rejected_pct": round(rej_pct, 2),
            "limit_pct": limit,
            "counts": counts,
            "note": "Aborted before save_outputs. Notify user or pass --force to override.",
        }

    j.interact("save_outputs", timeout=60)
    j.interact("shutdown_interactive", timeout=60)
    for _ in range(15):
        time.sleep(2)
        j.refresh()
        if j.status != "waiting":
            break

    outs = {k: getattr(v, "num_items", None) for k, v in j.model.spec.outputs.root.items()}
    return {
        "applied": True,
        "project": project_uid,
        "job": job_uid,
        "status": j.status,
        "thresholds": [{"field": f, "min": lo, "max": hi} for f, lo, hi in thresholds],
        "rejected": rejected,
        "total": total,
        "rejected_pct": round(rej_pct, 2),
        "outputs": outs,
    }


def inspect_summary(
    cfg: CsctlConfig,
    project_uid: str,
    job_uid: str,
    *,
    out_dir: str | None = None,
    n_mics: int = 4,
    stats_mics: int = 30,
    ncc_min: float = 0.3,
    power_mins: list[float] | None = None,
    power_max: float | None = None,
    ssh_lane: str | None = None,
) -> dict[str, Any]:
    """Fetch calibrated NCC/Power distributions and render montage + multi-threshold grid on the server."""
    project_uid, job_uid = project_uid.upper(), job_uid.upper()
    cs = connect_cryosparc(cfg.instance, timeout=max(cfg.instance.timeout, 60))
    proj = cs.find_project(project_uid)
    proj_dir = str(proj.dir).rstrip("/")
    j = proj.find_job(job_uid)
    if j.status != "waiting":
        raise RuntimeError(f"Expected {project_uid}-{job_uid} status 'waiting', got {j.status!r}.")

    mics_conn = j.model.spec.inputs.root.get("micrographs").connections
    if not mics_conn:
        raise RuntimeError(f"{project_uid}-{job_uid} has no connected 'micrographs' input.")
    mics_j = proj.find_job(mics_conn[0].job_uid)
    mics_ds = mics_j.load_output(mics_conn[0].output)

    uids = [str(u) for u in mics_ds["uid"]]
    n_mics_total = len(uids)
    has_df = "ctf/df1_A" in mics_ds and "ctf/df2_A" in mics_ds
    if has_df:
        dfs = 0.5 * (np.asarray(mics_ds["ctf/df1_A"], dtype=float) + np.asarray(mics_ds["ctf/df2_A"], dtype=float))
    else:
        dfs = np.arange(n_mics_total, dtype=float)

    den_col = "micrograph_blob_denoised/path" if "micrograph_blob_denoised/path" in mics_ds else "micrograph_blob/path"
    paths = [str(p) for p in mics_ds[den_col]]

    order = np.argsort(dfs)
    sel_indices = _sample_even_indices(order, max(1, int(n_mics)), low=0.1, high=0.9)
    stats_indices = _sample_even_indices(order, max(1, int(stats_mics)), low=0.0, high=1.0)

    picks_cache: dict[int, np.ndarray] = {}

    def _get_picks_for_idx(idx: int) -> np.ndarray:
        if idx not in picks_cache:
            raw = j.interact("get_picks", {"mic_uid": uids[idx]}, timeout=30)
            arr = np.asarray(raw, dtype=float)
            if arr.size == 0:
                arr = np.zeros((0, 4), dtype=float)
            picks_cache[idx] = arr
        return picks_cache[idx]

    # Visual micrographs for montage and threshold comparison grid
    payload_mics: list[dict[str, Any]] = []
    sample_ncc: list[np.ndarray] = []
    sample_pwr: list[np.ndarray] = []
    for idx in sel_indices:
        picks = _get_picks_for_idx(idx)
        if picks.size == 0 or picks.ndim != 2 or picks.shape[1] < 4:
            continue
        sample_ncc.append(picks[:, 2])
        sample_pwr.append(picks[:, 3])
        payload_mics.append(
            {
                "label": f"df={int(dfs[idx])}A" if has_df else f"mic_{idx}",
                "uid": uids[idx],
                "dpath": f"{proj_dir}/{paths[idx]}",
                "picks": picks.tolist(),
            }
        )

    # Multi-micrograph global calibrated statistics across defocus order
    global_ncc_parts: list[np.ndarray] = []
    global_pwr_parts: list[np.ndarray] = []
    n_stats_sampled = 0
    for idx in stats_indices:
        picks = _get_picks_for_idx(idx)
        if picks.size == 0:
            n_stats_sampled += 1
            continue
        if picks.ndim != 2 or picks.shape[1] < 4:
            continue
        n_stats_sampled += 1
        global_ncc_parts.append(picks[:, 2])
        global_pwr_parts.append(picks[:, 3])

    ncc_stats_sample = _stats_for_array(np.concatenate(sample_ncc)) if sample_ncc else {}
    pwr_stats_sample = _stats_for_array(np.concatenate(sample_pwr)) if sample_pwr else {}

    global_ncc_arr = np.concatenate(global_ncc_parts) if global_ncc_parts else np.array([], dtype=float)
    global_pwr_arr = np.concatenate(global_pwr_parts) if global_pwr_parts else np.array([], dtype=float)
    ncc_stats_global = _stats_for_array(global_ncc_arr, extended=True) if global_ncc_arr.size > 0 else {}
    pwr_stats_global = _stats_for_array(global_pwr_arr, extended=True) if global_pwr_arr.size > 0 else {}

    candidates = derive_candidate_thresholds(
        global_pwr_arr if global_pwr_arr.size > 0 else (np.concatenate(sample_pwr) if sample_pwr else np.array([], dtype=float)),
        ncc_min=ncc_min,
        power_mins=power_mins,
        power_max=power_max,
    )
    candidate_dicts = [
        {"ncc_min": float(c_ncc), "power_min": float(c_pmin), "power_max": float(c_pmax)}
        for c_ncc, c_pmin, c_pmax in candidates
    ]
    threshold_estimates = compute_threshold_estimates(
        global_ncc_arr,
        global_pwr_arr,
        candidates,
        n_mics_sampled=n_stats_sampled,
        n_mics_total=n_mics_total,
    )

    out_path = Path(out_dir).expanduser() if out_dir else Path(tempfile.gettempdir()) / f"csctl_{project_uid}_{job_uid}"
    out_path.mkdir(parents=True, exist_ok=True)
    local_jpg = out_path / f"{project_uid}_{job_uid}_inspect.jpg"
    local_grid_jpg = out_path / f"{project_uid}_{job_uid}_threshold_grid.jpg"

    lane = pick_ssh_lane(cfg.enabled_lanes() or cfg.lanes, data_path=proj_dir, preferred=ssh_lane)
    rpy = resolve_remote_python(lane)
    pid = os.getpid()
    remote_tmp_json = f"/tmp/csctl_inspect_{project_uid}_{job_uid}_{pid}.json"
    remote_tmp_jpg = f"/tmp/csctl_inspect_{project_uid}_{job_uid}_{pid}.jpg"
    remote_tmp_grid_jpg = f"/tmp/csctl_inspect_{project_uid}_{job_uid}_{pid}_grid.jpg"

    render_script = _build_inspect_render_script(remote_tmp_json, remote_tmp_jpg, remote_tmp_grid_jpg)
    render_payload = {
        "mics": payload_mics,
        "candidates": candidate_dicts,
    }

    # Write json via ssh stdin, run render, scp both jpegs, cleanup
    up_res = ssh_run(
        lane.ssh_host,
        f"cat > {shlex.quote(remote_tmp_json)}",
        timeout=30,
        stdin_text=json.dumps(render_payload),
    )
    if up_res.returncode != 0:
        raise RuntimeError(f"Failed to upload inspect payload: {up_res.stderr[:200]}")

    try:
        ren_res = ssh_run(lane.ssh_host, f"{shlex.quote(rpy)} -", timeout=120, stdin_text=render_script)
        if ren_res.returncode != 0:
            raise RuntimeError(f"Remote inspect render failed: {(ren_res.stderr or ren_res.stdout)[:300]}")
        cp_res = scp_from(lane.ssh_host, remote_tmp_jpg, str(local_jpg), timeout=60)
        if cp_res.returncode != 0:
            raise RuntimeError(f"Failed to scp inspect montage: {cp_res.stderr[:200]}")
        cp_grid = scp_from(lane.ssh_host, remote_tmp_grid_jpg, str(local_grid_jpg), timeout=60)
        if cp_grid.returncode != 0:
            raise RuntimeError(f"Failed to scp threshold grid: {cp_grid.stderr[:200]}")
    finally:
        ssh_run(
            lane.ssh_host,
            f"rm -f {shlex.quote(remote_tmp_json)} {shlex.quote(remote_tmp_jpg)} {shlex.quote(remote_tmp_grid_jpg)}",
            timeout=15,
        )

    return {
        "project": project_uid,
        "job": job_uid,
        "n_micrographs_total": n_mics_total,
        "n_micrographs_sampled": len(payload_mics),
        "n_micrographs_stats_sampled": n_stats_sampled,
        "ncc_stats_sample": ncc_stats_sample,
        "power_stats_sample": pwr_stats_sample,
        "ncc_stats_global": ncc_stats_global,
        "power_stats_global": pwr_stats_global,
        "candidate_thresholds": candidate_dicts,
        "threshold_estimates": threshold_estimates,
        "montage_jpg": str(local_jpg),
        "montage_kb": round(local_jpg.stat().st_size / 1024, 1),
        "threshold_grid_jpg": str(local_grid_jpg),
        "threshold_grid_kb": round(local_grid_jpg.stat().st_size / 1024, 1),
    }


def inspect_apply(
    cfg: CsctlConfig,
    project_uid: str,
    job_uid: str,
    *,
    ncc_min: float,
    power_min: float,
    power_max: float,
) -> dict[str, Any]:
    """Apply thresholds to waiting inspect_picks_v2 and shut down interactive server."""
    project_uid, job_uid = project_uid.upper(), job_uid.upper()
    cs = connect_cryosparc(cfg.instance, timeout=max(cfg.instance.timeout, 180))
    j = cs.find_job(project_uid, job_uid)
    if j.status != "waiting":
        raise RuntimeError(f"Expected {project_uid}-{job_uid} status 'waiting', got {j.status!r}.")

    r_thr = j.interact(
        "set_thresholds",
        {
            "ncc_score_thresh": float(ncc_min),
            "lpower_thresh_min": float(power_min),
            "lpower_thresh_max": float(power_max),
        },
        timeout=180,
    )
    j.interact("shutdown_interactive", timeout=60)
    for _ in range(30):
        time.sleep(3)
        j.refresh()
        if j.status in ("completed", "failed", "killed"):
            break

    outs = {k: getattr(v, "num_items", None) for k, v in j.model.spec.outputs.root.items()}
    return {
        "applied": True,
        "project": project_uid,
        "job": job_uid,
        "status": j.status,
        "thresholds": {"ncc_min": ncc_min, "power_min": power_min, "power_max": power_max},
        "interact_resp": str(r_thr)[:200],
        "outputs": outs,
    }
