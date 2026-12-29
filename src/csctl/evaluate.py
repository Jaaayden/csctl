"""Generalized Ab-Initio 3D visual+CC evaluation and NU Refinement comparison."""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import tempfile
from pathlib import Path
from typing import Any

from csctl.client import connect_cryosparc, pick_ssh_lane, resolve_remote_python, scp_from, ssh_run
from csctl.config import CsctlConfig


def _build_remote_eval_script(
    job_specs: list[dict[str, Any]],
    ref_spec: dict[str, Any] | None,
    out_prefix: str,
) -> str:
    return f"""
import glob, json, os, re, struct
from concurrent.futures import ProcessPoolExecutor
import numpy as np
from scipy.ndimage import affine_transform, gaussian_filter
from scipy.optimize import minimize
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from PIL import Image

JOB_SPECS = {job_specs!r}
REF_SPEC = {ref_spec!r}
OUT_PREFIX = {out_prefix!r}

def read_mrc_meta(path):
    with open(path, "rb") as f:
        hdr = f.read(1024)
        nx, ny, nz, mode = struct.unpack("<4i", hdr[:16])
        cella_x = struct.unpack("<3f", hdr[40:52])[0]
        nsymbt = struct.unpack("<i", hdr[92:96])[0]
        f.seek(1024 + nsymbt)
        dtype = {{0: np.int8, 1: np.int16, 2: np.float32, 6: np.uint16, 12: np.float16}}[mode]
        arr = np.fromfile(f, dtype=dtype, count=nx * ny * nz).reshape((nz, ny, nx)).astype(np.float32)
    psize = float(cella_x / nx) if (nx > 0 and cella_x > 0) else 0.0
    return arr, psize

def read_mrc(path):
    return read_mrc_meta(path)[0]

EVAL_MAX_BOX = 96

def cap_eval_box(vol, psize, max_box=EVAL_MAX_BOX):
    n = vol.shape[0]
    if n <= max_box:
        return vol, psize
    scale = float(n) / float(max_box)
    new_psize = float(psize * scale) if psize > 0 else 0.0
    out, _ = resample_volume_to_match(vol, psize, (max_box, max_box, max_box), new_psize)
    return out, new_psize

def resample_volume_to_match(vol, src_psize, target_shape, target_psize):
    if vol.shape == tuple(target_shape) and (
        src_psize <= 0 or target_psize <= 0 or abs(src_psize - target_psize) / target_psize <= 0.02
    ):
        return vol, False
    if src_psize > 0 and target_psize > 0:
        scale = float(target_psize / src_psize)
    else:
        scale = float(vol.shape[0] / target_shape[0])
    src = gaussian_filter(vol, sigma=0.45 * scale) if scale > 1.2 else vol
    c_in = (np.array(vol.shape, dtype=np.float64) - 1.0) / 2.0
    c_out = (np.array(target_shape, dtype=np.float64) - 1.0) / 2.0
    offset = c_in - scale * c_out
    resampled = affine_transform(
        src,
        np.eye(3) * scale,
        offset=offset,
        output_shape=tuple(target_shape),
        order=1,
        mode="constant",
        cval=0.0,
    ).astype(np.float32)
    return resampled, True

def principal_frame(vol):
    sm = gaussian_filter(vol, sigma=1.0)
    thr = np.percentile(sm, 97.5)
    mask = sm >= thr
    w = np.maximum(sm - thr, 0.0) * mask
    if w.sum() <= 0:
        return np.array([vol.shape[0] / 2] * 3), np.eye(3), np.array([1.0, 1.0, 1.0])
    zz, yy, xx = np.indices(vol.shape, dtype=np.float32)
    coords = np.stack([zz[mask], yy[mask], xx[mask]], axis=1)
    wts = w[mask]
    com = np.average(coords, axis=0, weights=wts)
    dc = coords - com
    cov = (dc * wts[:, None]).T @ dc / wts.sum()
    evals, evecs = np.linalg.eigh(cov)
    if np.linalg.det(evecs) < 0:
        evecs[:, 0] = -evecs[:, 0]
    return com, evecs, np.sqrt(np.maximum(evals, 1e-6))

def rot_matrix_zyx(a, b, c):
    ca, sa = np.cos(a), np.sin(a)
    cb, sb = np.cos(b), np.sin(b)
    cc, sc = np.cos(c), np.sin(c)
    Rz = np.array([[ca, -sa, 0], [sa, ca, 0], [0, 0, 1]])
    Ry = np.array([[cb, 0, sb], [0, 1, 0], [-sb, 0, cb]])
    Rx = np.array([[1, 0, 0], [0, cc, -sc], [0, sc, cc]])
    return Rz @ Ry @ Rx

def transform_to_frame(vol, com, R, out_shape=None, order=1):
    if out_shape is None:
        out_shape = vol.shape
    c_out = (np.array(out_shape) - 1) / 2.0
    offset = com - R @ c_out
    return affine_transform(vol, R, offset=offset, output_shape=out_shape, order=order, mode="constant", cval=0.0)

def corr3d(a, b, mask=None):
    if mask is not None:
        a = a[mask]; b = b[mask]
    else:
        a = a.ravel(); b = b.ravel()
    am = a - a.mean(); bm = b - b.mean()
    denom = np.sqrt((am * am).sum() * (bm * bm).sum())
    return float((am * bm).sum() / denom) if denom > 1e-12 else 0.0

def align_and_cc(vol, com_v, E_v, target_aligned, target_ds, mask_ds, ds_step):
    vol_ds = vol[::ds_step, ::ds_step, ::ds_step]
    com_ds = com_v / float(ds_step)
    signs = [
        (1,1,1),(1,-1,-1),(-1,1,-1),(-1,-1,1),
        (-1,1,1),(1,-1,1),(1,1,-1),(-1,-1,-1),
    ]
    coarse = {{"orig": [], "mirror": []}}
    for idx, sgn in enumerate(signs):
        hand = "orig" if idx < 4 else "mirror"
        E_try = E_v * np.array(sgn)[None, :]
        img0 = transform_to_frame(vol_ds, com_ds, E_try, out_shape=target_ds.shape, order=1)
        coarse[hand].append((corr3d(img0, target_ds, mask_ds), E_try))

    best = {{"orig": (-1.0, None), "mirror": (-1.0, None)}}
    for hand in ("orig", "mirror"):
        for _, E_try in sorted(coarse[hand], key=lambda x: x[0], reverse=True)[:2]:
            def obj(p, E=E_try):
                R_fine = E @ rot_matrix_zyx(p[0], p[1], p[2])
                sh = np.array([p[3], p[4], p[5]])
                img = transform_to_frame(vol_ds, com_ds + E @ sh, R_fine, out_shape=target_ds.shape, order=1)
                return -corr3d(img, target_ds, mask_ds)
            res = minimize(obj, np.zeros(6), method="Powell", options={{"maxiter": 60, "ftol": 1e-3, "xtol": 1e-2}})
            if -res.fun > best[hand][0]:
                best[hand] = (-res.fun, (E_try, res.x))

    out = {{}}
    for hand in ("orig", "mirror"):
        E_try, p = best[hand][1]
        R_fine = E_try @ rot_matrix_zyx(p[0], p[1], p[2])
        sh = np.array([p[3], p[4], p[5]]) * float(ds_step)
        img_full = transform_to_frame(vol, com_v + E_try @ sh, R_fine, out_shape=target_aligned.shape, order=1)
        out[hand] = corr3d(img_full, target_aligned)
    return out["orig"], out["mirror"]

def make_panel(vol):
    n = vol.shape[0]
    c = n // 2
    r = max(16, n // 3)
    sub = vol[max(0,c-r):min(n,c+r), max(0,c-r):min(n,c+r), max(0,c-r):min(n,c+r)]
    mid = sub.shape[0] // 2
    xy = sub[mid, :, :]
    xz = sub[:, mid, :]
    yz = sub[:, :, mid]
    mip = np.maximum(sub, 0).max(axis=2)
    vmax = float(np.percentile(sub, 99.6))
    norm = lambda a: np.clip(a / max(vmax, 1e-6), 0, 1)
    return np.concatenate([np.concatenate([norm(xy), norm(xz)], axis=1), np.concatenate([norm(yz), norm(mip)], axis=1)], axis=0)

def discover_classes(proj_dir, jid):
    pat = os.path.join(proj_dir, jid, f"{{jid}}_class_*_final_volume.mrc")
    files = sorted(glob.glob(pat))
    out = []
    for fp in files:
        m = re.search(r"_class_(\\d+)_final_volume\\.mrc$", os.path.basename(fp))
        if m:
            out.append((int(m.group(1)), fp))
    return out

_CTX = None
def _init(ref_aligned, ref_ds, mask_ds, ds_step):
    global _CTX
    _CTX = (ref_aligned, ref_ds, mask_ds, ds_step)

def _eval_one(spec):
    proj_dir, jid = spec["proj_dir"], spec["job"]
    ref_aligned, ref_ds, mask_ds, ds_step = _CTX
    classes = discover_classes(proj_dir, jid)
    vols, frames, metas, panels = [], [], [], []
    for c_idx, mrc_path in classes:
        cs_path = os.path.join(proj_dir, jid, f"{{jid}}_class_{{c_idx:02d}}_final_particles.cs")
        n_part = int(np.load(cs_path, mmap_mode="r").shape[0]) if os.path.exists(cs_path) else -1
        vol, v_psize = read_mrc_meta(mrc_path)
        vol, _ = cap_eval_box(vol, v_psize)
        com_v, E_v, sig_v = principal_frame(vol)
        if ref_aligned is not None:
            cc_o, cc_m = align_and_cc(vol, com_v, E_v, ref_aligned, ref_ds, mask_ds, ds_step)
        else:
            cc_o, cc_m = 0.0, 0.0
        self_al = transform_to_frame(vol, com_v, E_v, out_shape=vol.shape, order=1)
        vols.append(vol)
        frames.append((com_v, E_v, self_al))
        panels.append(make_panel(self_al).astype(np.float32))
        metas.append({{
            "job": jid, "class": c_idx, "n": n_part,
            "cc_orig": round(cc_o, 4), "cc_mirror": round(cc_m, 4), "cc_max": round(max(cc_o, cc_m), 4),
        }})
    pairs = {{}}
    for a in range(len(classes)):
        for b in range(a+1, len(classes)):
            t_al = frames[b][2]
            ds_s = max(1, t_al.shape[0] // 32)
            t_ds = t_al[::ds_s, ::ds_s, ::ds_s]
            zz, yy, xx = np.indices(t_ds.shape)
            cd = (t_ds.shape[0]-1)/2.0
            m_ds = ((zz-cd)**2+(yy-cd)**2+(xx-cd)**2) <= (t_ds.shape[0]*0.44)**2
            co, cm = align_and_cc(vols[a], frames[a][0], frames[a][1], t_al, t_ds, m_ds, ds_s)
            pairs[f"c{{classes[a][0]}}_vs_c{{classes[b][0]}}"] = {{"orig": round(co,4), "mirror": round(cm,4), "max": round(max(co,cm),4)}}
    return jid, metas, panels, pairs

def save_compact_jpg(fig, out_jpg):
    tmp_png = out_jpg + ".png"
    fig.savefig(tmp_png, bbox_inches="tight")
    plt.close(fig)
    im = Image.open(tmp_png).convert("RGB")
    if im.width > 1600:
        im = im.resize((1600, int(im.height * 1600 / im.width)), Image.LANCZOS)
    im.save(out_jpg, "JPEG", quality=85, optimize=True)
    os.unlink(tmp_png)

ref_aligned = ref_ds = mask_ds = None
ds_step = 3
ref_info = None
if REF_SPEC is not None:
    ref_path = os.path.join(REF_SPEC["proj_dir"], REF_SPEC["job"], f"{{REF_SPEC['job']}}_class_{{REF_SPEC['cls']:02d}}_final_volume.mrc")
    if not os.path.exists(ref_path):
        # Fallback to single-class/NU volume
        alt = sorted(glob.glob(os.path.join(REF_SPEC["proj_dir"], REF_SPEC["job"], "*.mrc")))
        ref_path = alt[0]
    ref_vol, ref_psize = read_mrc_meta(ref_path)
    orig_ref_shape, orig_ref_psize = ref_vol.shape, ref_psize
    target_shape = target_psize = None
    for sp in JOB_SPECS:
        cls_list = discover_classes(sp["proj_dir"], sp["job"])
        if cls_list:
            t_vol, t_ps = read_mrc_meta(cls_list[0][1])
            t_vol, t_ps = cap_eval_box(t_vol, t_ps)
            target_shape, target_psize = t_vol.shape, t_ps
            break
    did_resample = False
    if target_shape is not None:
        ref_vol, did_resample = resample_volume_to_match(ref_vol, ref_psize, target_shape, target_psize)
    ds_step = max(1, ref_vol.shape[0] // 32)
    com_r, E_r, sig_r = principal_frame(ref_vol)
    ref_aligned = transform_to_frame(ref_vol, com_r, E_r, out_shape=ref_vol.shape, order=1)
    ref_ds = ref_aligned[::ds_step, ::ds_step, ::ds_step]
    zz, yy, xx = np.indices(ref_ds.shape)
    cd = (ref_ds.shape[0]-1)/2.0
    mask_ds = ((zz-cd)**2+(yy-cd)**2+(xx-cd)**2) <= (ref_ds.shape[0]*0.44)**2
    ref_info = {{"ref": f"{{REF_SPEC['job']}} c{{REF_SPEC['cls']}}", "box": int(ref_vol.shape[0])}}
    if did_resample:
        ref_info["resampled_from"] = {{"box": int(orig_ref_shape[0]), "psize": round(orig_ref_psize, 4), "target_psize": round(target_psize or 0.0, 4)}}

with ProcessPoolExecutor(max_workers=min(6, max(1, len(JOB_SPECS))), initializer=_init, initargs=(ref_aligned, ref_ds, mask_ds, ds_step)) as ex:
    results = list(ex.map(_eval_one, JOB_SPECS))

# Save compact JPEG montages (<= 5 jobs per image)
jpg_files = []
chunk_size = 5
for ci in range(0, len(results), chunk_size):
    chunk = results[ci:ci+chunk_size]
    max_k = max((len(x[1]) for x in chunk), default=1)
    extra_row = 1 if ref_aligned is not None else 0
    nrows = len(chunk) + extra_row
    fig, axes = plt.subplots(nrows, max_k, figsize=(3.2*max_k, 3.3*nrows), dpi=115, squeeze=False)
    if ref_aligned is not None:
        axes[0, 0].imshow(make_panel(ref_aligned), cmap="gray_r")
        axes[0, 0].set_title(f"REF {{ref_info['ref']}}\\nbox={{ref_info['box']}}", fontsize=8, color="blue")
        axes[0, 0].set_xticks([]); axes[0, 0].set_yticks([])
        for col in range(1, max_k):
            axes[0, col].axis("off")
    for r_i, (jid, metas, panels, pairs) in enumerate(chunk):
        for c_i in range(max_k):
            ax = axes[r_i + extra_row, c_i]
            if c_i >= len(metas):
                ax.axis("off"); continue
            m = metas[c_i]
            ax.imshow(panels[c_i], cmap="gray_r")
            cc_s = f"\\nCC={{m['cc_orig']:.2f}}/m{{m['cc_mirror']:.2f}}" if ref_aligned is not None else ""
            ax.set_title(f"{{jid}} c{{m['class']}} ({{m['n']:,}}){{cc_s}}", fontsize=7.5, color="black")
            ax.set_xticks([]); ax.set_yticks([])
    plt.tight_layout()
    part = ci // chunk_size + 1
    out_jpg = f"{{OUT_PREFIX}}_part{{part}}.jpg"
    save_compact_jpg(fig, out_jpg)
    jpg_files.append(out_jpg)

payload = {{
    "ref": ref_info,
    "jobs": {{jid: metas for jid, metas, _, _ in results}},
    "pairs": {{jid: pairs for jid, _, _, pairs in results}},
    "jpg_files": jpg_files,
}}
print("EVAL_JSON_BEGIN")
print(json.dumps(payload))
"""


def _parse_ref_spec(cs: Any, default_proj: str, spec: str | None) -> dict[str, Any] | None:
    if not spec:
        return None
    parts = spec.split(":")
    if len(parts) == 3:
        puid, juid, cls_s = parts[0].upper(), parts[1].upper(), int(parts[2])
    elif len(parts) == 2:
        puid, juid, cls_s = default_proj.upper(), parts[0].upper(), int(parts[1])
    else:
        raise ValueError(f"Invalid --ref format {spec!r}; expected J:class or P:J:class")
    pdir = str(cs.find_project(puid).dir).rstrip("/")
    return {"proj_dir": pdir, "project": puid, "job": juid, "cls": cls_s}


def eval_abinit(
    cfg: CsctlConfig,
    project_uid: str,
    job_uids: list[str],
    *,
    ref_spec: str | None = None,
    out_dir: str | None = None,
    ssh_lane: str | None = None,
) -> dict[str, Any]:
    """Evaluate one or more Ab-Initio jobs remotely with 3D CC + compact JPEG montages."""
    project_uid = project_uid.upper()
    jobs = [j.upper() for j in job_uids]
    cs = connect_cryosparc(cfg.instance, timeout=max(cfg.instance.timeout, 30))
    proj_dir = str(cs.find_project(project_uid).dir).rstrip("/")
    ref_parsed = _parse_ref_spec(cs, project_uid, ref_spec)

    lane = pick_ssh_lane(cfg.enabled_lanes() or cfg.lanes, data_path=proj_dir, preferred=ssh_lane)
    rpy = resolve_remote_python(lane)
    remote_prefix = f"/tmp/csctl_abinit_{project_uid}_{os.getpid()}"
    job_specs = [{"proj_dir": proj_dir, "job": j} for j in jobs]
    script = _build_remote_eval_script(job_specs, ref_parsed, remote_prefix)

    res = ssh_run(lane.ssh_host, f"{shlex.quote(rpy)} -", timeout=240, stdin_text=script)
    if res.returncode != 0:
        raise RuntimeError(f"Remote eval_abinit failed: {(res.stderr or res.stdout)[-400:]}")
    if "EVAL_JSON_BEGIN" not in res.stdout:
        raise RuntimeError(f"Unexpected eval_abinit output: {res.stdout[-300:]}")

    data = json.loads(res.stdout.split("EVAL_JSON_BEGIN", 1)[1].strip())
    local_dir = Path(out_dir).expanduser() if out_dir else Path(tempfile.gettempdir()) / f"csctl_abinit_{project_uid}"
    local_dir.mkdir(parents=True, exist_ok=True)
    local_jpgs: list[str] = []
    remote_jpgs = data.pop("jpg_files", [])
    try:
        for rjpg in remote_jpgs:
            ljpg = local_dir / os.path.basename(rjpg)
            cp = scp_from(lane.ssh_host, rjpg, str(ljpg), timeout=60)
            if cp.returncode == 0:
                local_jpgs.append(str(ljpg))
    finally:
        if remote_jpgs:
            rm_list = " ".join(shlex.quote(p) for p in remote_jpgs)
            ssh_run(lane.ssh_host, f"rm -f {rm_list}", timeout=15)

    # Save summary JSON locally
    data["project"] = project_uid
    data["montages"] = local_jpgs
    json_path = local_dir / f"{project_uid}_{'_'.join(jobs[:3])}_eval.json"
    json_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    data["summary_json"] = str(json_path)
    return data


def _fsc_res_at(freqs: list[float], vals: list[float], cutoff: float = 0.143) -> str | None:
    """Linearly interpolate resolution (1/freq in A) at the first drop below cutoff."""
    started = False
    for i in range(len(freqs)):
        v = vals[i]
        f = freqs[i]
        if f <= 0:
            continue
        if v >= 0.5:
            started = True
        if not started:
            continue
        if v < cutoff:
            if i == 0:
                return f"{1.0 / f:.2f}A"
            f0, v0 = freqs[i - 1], vals[i - 1]
            if v0 > v and f > f0:
                frac = (v0 - cutoff) / (v0 - v)
                f_cross = f0 + frac * (f - f0)
            else:
                f_cross = f
            return f"{1.0 / f_cross:.2f}A" if f_cross > 0 else None
    return None


def parse_fsc_txt(raw_text: str, cutoff: float = 0.143) -> dict[str, str]:
    """Parse CryoSPARC v5 FSC .txt asset into 0.143 resolutions for all 6 curves."""
    freqs: list[float] = []
    cols: dict[str, list[float]] = {
        "no_mask": [],
        "spherical": [],
        "loose": [],
        "res_mask": [],
        "tight": [],
        "corrected": [],
    }
    col_map = [
        ("no_mask", 2),
        ("spherical", 3),
        ("loose", 4),
        ("res_mask", 5),
        ("tight", 6),
        ("corrected", 7),
    ]
    for line in raw_text.splitlines():
        parts = line.strip().split()
        if len(parts) < 8:
            continue
        try:
            f = float(parts[1])
            vals = [float(parts[idx]) for _, idx in col_map]
        except ValueError:
            continue
        freqs.append(f)
        for (name, _), v in zip(col_map, vals):
            cols[name].append(v)

    out: dict[str, str] = {}
    if not freqs:
        return out
    for name, _ in col_map:
        res = _fsc_res_at(freqs, cols[name], cutoff=cutoff)
        if res is not None:
            out[name] = res
    return out


def compare_nu(cfg: CsctlConfig, project_uid: str, job_uids: list[str]) -> dict[str, Any]:
    """Compare NU/Local Refinement jobs using all 6 FSC curves from v5 FSC .txt assets, cFAR, and B-factor."""
    project_uid = project_uid.upper()
    cs = connect_cryosparc(cfg.instance, timeout=max(cfg.instance.timeout, 30))
    proj = cs.find_project(project_uid)

    rows: list[dict[str, Any]] = []
    for juid in [j.upper() for j in job_uids]:
        j = proj.find_job(juid)
        events = cs.api.jobs.get_event_logs(project_uid, juid)

        res_map: dict[str, str] = {}
        cfar = ""
        cfsc = ""
        bfactor = ""
        fsc_txt_fileid: str | None = None
        fsc_autotight_fileid: str | None = None

        for ev in events:
            t = str(getattr(ev, "text", "") or "").strip()
            ev_type = getattr(ev, "type", None)
            if ev_type == "image" and t.startswith("FSC Iteration"):
                imgfiles = getattr(ev, "imgfiles", None) or []
                for imf in imgfiles:
                    d = imf.model_dump() if hasattr(imf, "model_dump") else (imf if isinstance(imf, dict) else {})
                    if d.get("filetype") == "txt" and d.get("fileid"):
                        fid = str(d["fileid"])
                        fsc_txt_fileid = fid
                        if "auto-tightening" in t.lower():
                            fsc_autotight_fileid = fid
                        break
                continue

            m_filt = re.search(r"Output map filtered by fsc_autotight, band-limited at radius\s+[0-9.]+\s*\(([0-9.]+A)\)", t, re.I)
            if m_filt:
                res_map["filtered"] = m_filt.group(1)
            m_gs = re.search(r"GSFSC\s+Resolution[:\s]+([0-9.]+\s*A)", t, re.I)
            if m_gs:
                res_map["gsfsc"] = m_gs.group(1)
            m_cfar = re.search(r"cFAR[:\s=]+([0-9.]+)", t, re.I)
            if m_cfar:
                cfar = m_cfar.group(1)
            m_cfsc = re.search(r"cFSCs?\s*range[:\s]+([0-9.\s\-–]+A?)", t, re.I)
            if m_cfsc:
                cfsc = m_cfsc.group(1).strip()
            m_bf = re.search(r"B-?factor(?:\s+of)?[:\s=]+(-?[0-9.]+)", t, re.I)
            if m_bf:
                bfactor = m_bf.group(1)

        chosen_fid = fsc_autotight_fileid or fsc_txt_fileid
        if chosen_fid:
            try:
                buf = io.BytesIO()
                cs.download_asset(chosen_fid, buf)
                parsed = parse_fsc_txt(buf.getvalue().decode("utf-8", errors="replace"))
                res_map.update(parsed)
            except Exception as exc:
                res_map["fsc_parse_error"] = str(exc)[:120]

        n_particles = None
        try:
            outs = j.model.spec.outputs.root
            if "particles" in outs:
                n_particles = getattr(outs["particles"], "num_items", None)
        except Exception:
            pass

        rows.append(
            {
                "job": juid,
                "type": j.type,
                "status": j.status,
                "title": getattr(j.model, "title", "") or "",
                "particles": n_particles,
                "fsc": res_map,
                "cfar": cfar,
                "cfsc_range": cfsc,
                "bfactor": bfactor,
            }
        )
    return {"project": project_uid, "jobs": rows}


def format_nu_comparison(data: dict[str, Any]) -> str:
    lines = [
        f"Project {data['project']} NU/Refinement Comparison:",
        "| Job | Status | Particles | NoMask | Spherical | Loose | Res | AutoTight | Corrected | Filtered | B-factor |",
        "| :--- | :--- | ---: | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for r in data["jobs"]:
        f = r["fsc"]
        n_s = f"{r['particles']:,}" if r["particles"] is not None else "-"
        lines.append(
            f"| {r['job']} | {r['status']} | {n_s} | {f.get('no_mask','-')} "
            f"| {f.get('spherical','-')} | {f.get('loose','-')} | {f.get('res_mask','-')} "
            f"| {f.get('tight','-')} | {f.get('corrected','-')} | {f.get('filtered', f.get('gsfsc','-'))} | {r['bfactor'] or '-'} |"
        )
    return "\n".join(lines)
