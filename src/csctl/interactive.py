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


def _stats_for_array(arr: np.ndarray) -> dict[str, Any]:
    a = np.asarray(arr, dtype=float)
    valid = a[np.isfinite(a)]
    if valid.size == 0:
        return {"n": 0, "nan": int(a.size)}
    pcts = np.percentile(valid, [0, 0.5, 1, 5, 50, 95, 99, 99.5, 100])
    s = np.sort(valid)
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
    n_mics: int = 3,
    ssh_lane: str | None = None,
) -> dict[str, Any]:
    """Fetch NCC/Power distribution and render compact JPEG montage on the server."""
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
    if "ctf/df1_A" in mics_ds and "ctf/df2_A" in mics_ds:
        dfs = 0.5 * (np.asarray(mics_ds["ctf/df1_A"], dtype=float) + np.asarray(mics_ds["ctf/df2_A"], dtype=float))
    else:
        dfs = np.arange(len(uids), dtype=float)

    den_col = "micrograph_blob_denoised/path" if "micrograph_blob_denoised/path" in mics_ds else "micrograph_blob/path"
    paths = [str(p) for p in mics_ds[den_col]]

    order = np.argsort(dfs)
    q_idx = np.linspace(0.1, 0.9, max(1, n_mics))
    sel_indices = [int(order[int(q * (len(order) - 1))]) for q in q_idx]

    payload_mics: list[dict[str, Any]] = []
    all_ncc: list[np.ndarray] = []
    all_pwr: list[np.ndarray] = []
    for idx in sel_indices:
        uid = uids[idx]
        picks = np.asarray(j.interact("get_picks", {"mic_uid": uid}, timeout=30), dtype=float)
        if picks.size == 0 or picks.ndim != 2 or picks.shape[1] < 4:
            continue
        all_ncc.append(picks[:, 2])
        all_pwr.append(picks[:, 3])
        payload_mics.append(
            {
                "label": f"df={int(dfs[idx])}A" if "ctf/df1_A" in mics_ds else f"mic_{idx}",
                "uid": uid,
                "dpath": f"{proj_dir}/{paths[idx]}",
                "picks": picks.tolist(),
            }
        )

    ncc_stats = _stats_for_array(np.concatenate(all_ncc)) if all_ncc else {}
    pwr_stats = _stats_for_array(np.concatenate(all_pwr)) if all_pwr else {}

    out_path = Path(out_dir).expanduser() if out_dir else Path(tempfile.gettempdir()) / f"csctl_{project_uid}_{job_uid}"
    out_path.mkdir(parents=True, exist_ok=True)
    local_jpg = out_path / f"{project_uid}_{job_uid}_inspect.jpg"

    lane = pick_ssh_lane(cfg.enabled_lanes() or cfg.lanes, data_path=proj_dir, preferred=ssh_lane)
    rpy = resolve_remote_python(lane)
    remote_tmp_json = f"/tmp/csctl_inspect_{project_uid}_{job_uid}_{os.getpid()}.json"
    remote_tmp_jpg = f"/tmp/csctl_inspect_{project_uid}_{job_uid}_{os.getpid()}.jpg"

    render_script = f"""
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

with open({remote_tmp_json!r}) as f:
    items = json.load(f)

n = max(1, len(items))
fig, axes = plt.subplots(2, n, figsize=(5.2*n, 8.8), dpi=115)
if n == 1:
    axes = np.array([[axes[0]], [axes[1]]])

for col, it in enumerate(items):
    img = read_mrc_2d(it["dpath"])
    ny, nx = img.shape
    lo, hi = np.percentile(img, [1, 99])
    picks = np.array(it["picks"], dtype=float)
    xs, ys, ncc, pwr = picks[:,0]*nx, picks[:,1]*ny, picks[:,2], picks[:,3]

    b = 4
    img_b = img[:(ny//b)*b, :(nx//b)*b].reshape(ny//b, b, nx//b, b).mean(axis=(1,3))
    ax = axes[0, col]
    ax.imshow(img_b, cmap="gray", vmin=lo, vmax=hi, origin="lower", extent=[0, nx, 0, ny])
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
    ax2.hist2d(pwr, ncc, bins=45, cmap="viridis")
    ax2.set_xlabel("Local Power", fontsize=8)
    ax2.set_ylabel("NCC", fontsize=8)
    ax2.set_title("Power (cyan<=p5, red>=p95)", fontsize=8)

plt.tight_layout()
png_tmp = {remote_tmp_jpg!r} + ".png"
fig.savefig(png_tmp, bbox_inches="tight")
plt.close(fig)
im = Image.open(png_tmp).convert("RGB")
if im.width > 1600:
    nh = int(im.height * 1600 / im.width)
    im = im.resize((1600, nh), Image.LANCZOS)
im.save({remote_tmp_jpg!r}, "JPEG", quality=85, optimize=True)
os.unlink(png_tmp)
print(os.path.getsize({remote_tmp_jpg!r}))
"""
    # Write json via ssh stdin, run render, scp jpeg, cleanup
    up_res = ssh_run(
        lane.ssh_host,
        f"cat > {shlex.quote(remote_tmp_json)}",
        timeout=30,
        stdin_text=json.dumps(payload_mics),
    )
    if up_res.returncode != 0:
        raise RuntimeError(f"Failed to upload inspect payload: {up_res.stderr[:200]}")

    try:
        ren_res = ssh_run(lane.ssh_host, f"{shlex.quote(rpy)} -", timeout=90, stdin_text=render_script)
        if ren_res.returncode != 0:
            raise RuntimeError(f"Remote inspect render failed: {(ren_res.stderr or ren_res.stdout)[:300]}")
        cp_res = scp_from(lane.ssh_host, remote_tmp_jpg, str(local_jpg), timeout=60)
        if cp_res.returncode != 0:
            raise RuntimeError(f"Failed to scp inspect montage: {cp_res.stderr[:200]}")
    finally:
        ssh_run(
            lane.ssh_host,
            f"rm -f {shlex.quote(remote_tmp_json)} {shlex.quote(remote_tmp_jpg)}",
            timeout=15,
        )

    return {
        "project": project_uid,
        "job": job_uid,
        "n_micrographs_sampled": len(payload_mics),
        "ncc_stats_sample": ncc_stats,
        "power_stats_sample": pwr_stats,
        "montage_jpg": str(local_jpg),
        "montage_kb": round(local_jpg.stat().st_size / 1024, 1),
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
