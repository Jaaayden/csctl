"""Read-only CryoSPARC project/workspace exporter for methodology learning and paper reporting."""

from __future__ import annotations

import ast
import io
import math
import os
import re
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from csctl.client import connect_cryosparc
from csctl.config import CsctlConfig, mask_secret
from csctl.evaluate import parse_fsc_txt
from csctl.jobs import _dump, _iso, _load_job_register_specs
from csctl.pipelines import parse_rbmc_hyperparams
from csctl.watch import format_duration

_ELIGIBLE_STATUSES = {"completed", "waiting"}
_REFINEMENT_TYPES = {
    "nonuniform_refine_new",
    "homo_refine_new",
    "new_local_refine",
    "homo_reconstruct",
}
_DIAGNOSTIC_TYPES = {
    "local_resolution",
    "orientation_diagnostics",
    "deepemhancer",
    "sharpen",
}
_IGNORED_DEFAULT_NONE_KEYS = {"random_seed", "random_seed_default"}
_KEY_PARAM_NAMES = (
    "refine_symmetry",
    "abinit_symmetry",
    "multirefine_symmetry",
    "class3D_symmetry",
    "od_scf_sym",
    "do_dynamic_mask",
    "refine_mask",
    "box_size_pix",
    "abinit_K",
    "class2D_K",
    "class3D_N_K",
    "locres_fsc_thresh",
    "max_processing_stage",
)
_PATH_PARAM_KEYS = {"blob_paths", "gainref_path", "defect_path", "xml_paths"}
_PATH_PARAM_SUFFIXES = ("_path", "_paths", "_dir")
_CURATE_KEY_FIELDS = (
    "defocus_avg",
    "ctf_fit_to_A",
    "astigmatism",
    "ice_thickness_rel",
    "motion_total_pix",
    "df_tilt_angle",
    "avg_intensity",
)
_FUNNEL_PICKER_TYPES = (
    "blob_picker_gpu",
    "template_picker_gpu",
    "topaz_extract",
    "picker_deep_infer",
)


def _job_sort_key(uid: str) -> tuple[int, str]:
    m = re.match(r"^J(\d+)$", uid.upper())
    if m:
        return (int(m.group(1)), uid.upper())
    return (10**9, uid.upper())


def _normalize_uids(items: list[str] | None, prefix: str) -> list[str]:
    if not items:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        for part in str(raw).split(","):
            s = part.strip().upper()
            if not s:
                continue
            if prefix and not s.startswith(prefix):
                s = f"{prefix}{s}"
            if s not in seen:
                seen.add(s)
                out.append(s)
    return out


def _param_equal(val: Any, default: Any, *, param_type: str | None = None) -> bool:
    if param_type == "boolean":
        if isinstance(val, (bool, int)) and isinstance(default, (bool, int)):
            if val in (0, 1, True, False) and default in (0, 1, True, False):
                return bool(val) == bool(default)
    if isinstance(val, bool) != isinstance(default, bool):
        return False
    if isinstance(val, (int, float)) and isinstance(default, (int, float)):
        return math.isclose(float(val), float(default), rel_tol=1e-5, abs_tol=1e-7)
    return val == default


def _is_path_key(key: str) -> bool:
    low = key.lower()
    return low in _PATH_PARAM_KEYS or low.endswith(_PATH_PARAM_SUFFIXES)


def _looks_like_abs_path(s: str) -> bool:
    st = s.strip()
    if st.startswith("/"):
        return True
    if re.match(r"^[A-Za-z]:[\\/]", st):
        return True
    return False


def _redact_path_str(val: str, *, is_dir: bool = False) -> str:
    st = val.strip()
    if not st or not _looks_like_abs_path(st):
        return val
    if is_dir:
        return "<REDACTED_PATH>"
    # Handle both POSIX and Windows separators cleanly
    norm = st.replace("\\", "/").rstrip("/")
    if not norm:
        return "<REDACTED_PATH>"
    base = norm.rsplit("/", 1)[-1]
    if not base:
        return "<REDACTED_PATH>"
    return f"<REDACTED_PATH>/{base}"


def _redact_value(val: Any, *, is_dir: bool = False) -> Any:
    if isinstance(val, str):
        return _redact_path_str(val, is_dir=is_dir)
    if isinstance(val, list):
        return [_redact_value(x, is_dir=is_dir) for x in val]
    if isinstance(val, tuple):
        return [_redact_value(x, is_dir=is_dir) for x in val]
    if isinstance(val, dict):
        return {k: _redact_value(v, is_dir=_is_path_key(str(k)) and str(k).lower().endswith("_dir")) for k, v in val.items()}
    return val


def _redact_project_params(params: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in params.items():
        if isinstance(v, str) and (_looks_like_abs_path(v) or _is_path_key(k)):
            out[k] = _redact_path_str(v, is_dir=k.lower().endswith("_dir"))
        else:
            out[k] = v
    return out


def _get_reg_params(reg_spec: dict[str, Any] | None) -> dict[str, Any]:
    if not reg_spec:
        return {}
    raw = reg_spec.get("params") or {}
    if isinstance(raw, dict):
        return raw
    return _dump(raw)


def _get_reg_default(reg_params: dict[str, Any], key: str) -> tuple[bool, Any, str | None]:
    if key not in reg_params:
        return False, None, None
    entry = reg_params[key]
    if isinstance(entry, dict):
        return True, entry.get("default"), entry.get("type")
    return True, getattr(entry, "default", None), getattr(entry, "type", None)


def _diff_params(
    job_params: dict[str, Any],
    reg_spec: dict[str, Any] | None,
    *,
    redact_paths: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    reg_params = _get_reg_params(reg_spec)
    non_default: dict[str, Any] = {}
    key_params: dict[str, Any] = {}

    for k, v in job_params.items():
        if v is None:
            continue
        has_def, default_val, p_type = _get_reg_default(reg_params, k)
        is_key = k in _KEY_PARAM_NAMES
        redacted_v = _redact_value(v, is_dir=k.lower().endswith("_dir")) if (redact_paths and _is_path_key(k)) else v
        if is_key:
            key_params[k] = redacted_v
        if k in _IGNORED_DEFAULT_NONE_KEYS and default_val is None:
            continue
        if has_def and _param_equal(v, default_val, param_type=p_type):
            continue
        non_default[k] = redacted_v

    return non_default, key_params


def _hist_quantiles(
    counts: Any,
    edges: Any,
    quantiles: tuple[float, ...] = (0.0, 0.05, 0.5, 0.95, 1.0),
) -> dict[str, float] | None:
    if not isinstance(counts, list) or not isinstance(edges, list):
        return None
    if len(counts) == 0 or len(edges) != len(counts) + 1:
        return None
    try:
        c = [float(x) for x in counts]
        e = [float(x) for x in edges]
    except (TypeError, ValueError):
        return None
    total = sum(max(0.0, x) for x in c)
    if total <= 0.0:
        return None

    first_nz = next((i for i, x in enumerate(c) if x > 0), 0)
    last_nz = len(c) - 1 - next((i for i, x in enumerate(reversed(c)) if x > 0), 0)

    def _q(q: float) -> float:
        if q <= 0.0:
            return e[first_nz]
        if q >= 1.0:
            return e[last_nz + 1]
        target = q * total
        acc = 0.0
        for i, cnt in enumerate(c):
            cnt_pos = max(0.0, cnt)
            if acc + cnt_pos >= target and cnt_pos > 0:
                frac = (target - acc) / cnt_pos
                return e[i] + frac * (e[i + 1] - e[i])
            acc += cnt_pos
        return e[last_nz + 1]

    labels = {0.0: "min", 0.05: "p5", 0.5: "median", 0.95: "p95", 1.0: "max"}
    out: dict[str, float] = {}
    for q in quantiles:
        name = labels.get(q, f"p{int(round(q * 100))}")
        out[name] = round(_q(q), 3)
    return out


def _round_opt(val: Any, ndigits: int = 2) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return round(f, ndigits)


def _extract_fsc_from_dict(d: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if d.get("N") is not None:
        try:
            out["box_size_pix"] = int(d["N"])
        except (TypeError, ValueError):
            pass
    if d.get("psize") is not None:
        ps = _round_opt(d.get("psize"), 4)
        if ps is not None:
            out["psize_A"] = ps

    fsc_0143: dict[str, float] = {}
    map_0143 = (
        ("no_mask", "radwn_nomask_A"),
        ("spherical", "radwn_sphericalmask_A"),
        ("loose", "radwn_loosemask_A"),
        ("res_mask", "radwn_resmask_A"),
        ("tight", "radwn_autotight_A"),
        ("corrected", "radwn_autotight_noisesub_A"),
        ("final", "radwn_final_A"),
    )
    for label, key in map_0143:
        rv = _round_opt(d.get(key), 2)
        if rv is not None and rv > 0:
            fsc_0143[label] = rv

    fsc_05: dict[str, float] = {}
    map_05 = (
        ("no_mask", "radwn_nomask_05_A"),
        ("tight", "radwn_autotight_05_A"),
        ("corrected", "radwn_autotight_noisesub_05_A"),
    )
    for label, key in map_05:
        rv = _round_opt(d.get(key), 2)
        if rv is not None and rv > 0:
            fsc_05[label] = rv

    if fsc_0143:
        out["fsc_0143"] = fsc_0143
    if fsc_05:
        out["fsc_05"] = fsc_05
    return out


def _safe_pct(part: int | None, whole: int | None) -> float | None:
    if part is None or whole is None or whole <= 0:
        return None
    return round(part / whole * 100.0, 2)


def _extract_inputs_and_parents(model: Any) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    inputs_out: dict[str, list[dict[str, Any]]] = {}
    parents: set[str] = set()

    for puid in getattr(model, "parents", None) or []:
        if puid:
            parents.add(str(puid).upper())

    spec = getattr(model, "spec", None)
    inp_obj = getattr(spec, "inputs", None)
    root = getattr(inp_obj, "root", None) or {}
    if isinstance(root, dict):
        for slot_name, slot_val in root.items():
            conns = getattr(slot_val, "connections", None) or []
            if not conns:
                continue
            entries: list[dict[str, Any]] = []
            for c in conns:
                c_job = str(getattr(c, "job_uid", "") or "").upper()
                c_out = str(getattr(c, "output", "") or "")
                if c_job:
                    parents.add(c_job)
                entry: dict[str, Any] = {"job": c_job, "output": c_out}
                overrides: list[list[str]] = []
                for ir in getattr(c, "results", None) or []:
                    ir_name = str(getattr(ir, "name", "") or "")
                    ir_res = str(getattr(ir, "result", "") or "")
                    if ir_name and ir_res and ir_res != ir_name:
                        overrides.append([ir_name, ir_res])
                if overrides:
                    entry["slot_overrides"] = overrides
                entries.append(entry)
            inputs_out[slot_name] = entries

    return inputs_out, parents


def _extract_outputs_raw(model: Any) -> dict[str, dict[str, Any]]:
    spec = getattr(model, "spec", None)
    out_obj = getattr(spec, "outputs", None)
    root = getattr(out_obj, "root", None) or {}
    outputs: dict[str, dict[str, Any]] = {}
    if isinstance(root, dict):
        for k, v in root.items():
            ni = getattr(v, "num_items", None)
            summary = getattr(v, "summary", None)
            lss = getattr(v, "latest_summary_stats", None)
            outputs[k] = {
                "type": getattr(v, "type", None) or "",
                "num_items": int(ni) if ni is not None else None,
                "summary": summary if isinstance(summary, dict) else {},
                "lss": lss if isinstance(lss, dict) else {},
            }
    return outputs


def _event_texts(events: list[Any]) -> list[str]:
    out: list[str] = []
    for ev in events:
        txt = getattr(ev, "text", None)
        if txt:
            out.append(str(txt).strip())
    return out


def _fetch_events(
    cs: Any,
    puid: str,
    juid: str,
    cache: dict[str, list[Any]],
) -> list[Any]:
    if juid not in cache:
        try:
            cache[juid] = list(cs.api.jobs.get_event_logs(puid, juid))
        except Exception:
            cache[juid] = []
    return cache[juid]


def _extract_class_list(
    outputs: dict[str, dict[str, Any]],
    *,
    include_fsc: bool = False,
) -> tuple[list[dict[str, Any]], int | None, float | None]:
    cls_indices: list[int] = []
    for k in outputs:
        m = re.match(r"^particles_class_(\d+)$", k)
        if m:
            cls_indices.append(int(m.group(1)))
    cls_indices.sort()

    counts: list[int] = []
    for ci in cls_indices:
        ni = outputs[f"particles_class_{ci}"]["num_items"]
        counts.append(int(ni) if ni is not None else 0)
    total = sum(counts)

    classes: list[dict[str, Any]] = []
    box_size: int | None = None
    psize_A: float | None = None
    for ci, n_part in zip(cls_indices, counts):
        row: dict[str, Any] = {
            "class": ci,
            "particles": n_part,
            "pct": _safe_pct(n_part, total),
        }
        vout = outputs.get(f"volume_class_{ci}")
        if vout:
            vsum = vout["summary"]
            vlss = vout["lss"]
            if box_size is None:
                shp = vsum.get("map/shape")
                if isinstance(shp, (list, tuple)) and len(shp) > 0:
                    box_size = int(shp[0])
            if psize_A is None and vsum.get("map/psize_A") is not None:
                psize_A = _round_opt(vsum.get("map/psize_A"), 4)
            if include_fsc and vlss:
                for dst_k, src_k in (
                    ("fsc_final_A", "radwn_final_A"),
                    ("fsc_nomask_A", "radwn_nomask_A"),
                    ("fsc_resmask_A", "radwn_resmask_A"),
                ):
                    rv = _round_opt(vlss.get(src_k), 2)
                    if rv is not None and rv > 0:
                        row[dst_k] = rv
        classes.append(row)

    return classes, box_size, psize_A


def _imgfile_info(imf: Any) -> tuple[str, str]:
    if hasattr(imf, "model_dump"):
        d = imf.model_dump()
        return str(d.get("fileid") or ""), str(d.get("filetype") or "").lower().lstrip(".")
    if isinstance(imf, dict):
        return str(imf.get("fileid") or ""), str(imf.get("filetype") or "").lower().lstrip(".")
    return str(getattr(imf, "fileid", "") or ""), str(getattr(imf, "filetype", "") or "").lower().lstrip(".")


def _parse_fsc_from_events(cs: Any, events: list[Any]) -> dict[str, Any]:
    res_map: dict[str, float] = {}
    bfactor: float | None = None
    cfar: float | None = None
    fsc_txt_fileid: str | None = None
    fsc_autotight_fileid: str | None = None

    for ev in events:
        t = str(getattr(ev, "text", "") or "").strip()
        ev_type = getattr(ev, "type", None)
        if ev_type == "image" and t.startswith("FSC Iteration"):
            imgfiles = getattr(ev, "imgfiles", None) or []
            for imf in imgfiles:
                fid, ft = _imgfile_info(imf)
                if ft == "txt" and fid:
                    fsc_txt_fileid = fid
                    if "auto-tightening" in t.lower():
                        fsc_autotight_fileid = fid
                    break
            continue
        m_bf = re.search(r"B-?factor(?:\s+of)?[:\s=]+(-?[0-9.]+)", t, re.I)
        if m_bf:
            bfactor = _round_opt(m_bf.group(1), 2)
        m_cf = re.search(r"cFAR[:\s=]+([0-9.]+)", t, re.I)
        if m_cf:
            cfar = _round_opt(m_cf.group(1), 4)
        m_gs = re.search(r"GSFSC\s+Resolution[:\s]+([0-9.]+)\s*A", t, re.I)
        if m_gs:
            gv = _round_opt(m_gs.group(1), 2)
            if gv is not None:
                res_map["gsfsc"] = gv

    chosen_fid = fsc_autotight_fileid or fsc_txt_fileid
    if chosen_fid:
        try:
            buf = io.BytesIO()
            cs.download_asset(chosen_fid, buf)
            parsed = parse_fsc_txt(buf.getvalue().decode("utf-8", errors="replace"))
            for k, v in parsed.items():
                rv = _round_opt(v.rstrip("A"), 2)
                if rv is not None:
                    res_map[k] = rv
        except Exception:
            pass

    out: dict[str, Any] = {}
    if res_map:
        out["fsc_0143"] = res_map
    if bfactor is not None and bfactor != 0:
        out["guinier_bfactor_A2"] = bfactor
    if cfar is not None:
        out["cfar"] = cfar
    return out


def _parse_local_res_events(events: list[Any]) -> dict[str, float] | None:
    texts = _event_texts(events)
    for i, line in enumerate(texts):
        if "local resolution stats" in line.lower():
            candidates = texts[i + 1 : i + 3]
            for nxt in candidates:
                m = re.search(r"\(([^)]+)\)", nxt)
                if not m:
                    continue
                try:
                    vals = ast.literal_eval(f"({m.group(1)})")
                except (ValueError, SyntaxError):
                    continue
                if isinstance(vals, tuple) and len(vals) == 5:
                    return {
                        "min_A": round(float(vals[0]), 3),
                        "p25_A": round(float(vals[1]), 3),
                        "median_A": round(float(vals[2]), 3),
                        "p75_A": round(float(vals[3]), 3),
                        "max_A": round(float(vals[4]), 3),
                    }
    return None


def _parse_inspect_thresholds(events: list[Any]) -> dict[str, float]:
    found: dict[str, float] = {}
    for line in _event_texts(events):
        m = re.search(r"NCC\s+score\s*>\s*(-?[0-9.]+)", line, re.I)
        if m:
            found["ncc_min"] = float(m.group(1))
        m = re.search(r"Local\s+power\s*>\s*(-?[0-9.]+)", line, re.I)
        if m:
            found["power_min"] = float(m.group(1))
        m = re.search(r"Local\s+power\s*<\s*(-?[0-9.]+)", line, re.I)
        if m:
            found["power_max"] = float(m.group(1))
    return found


def _extract_job_metrics(
    cs: Any,
    puid: str,
    juid: str,
    jtype: str,
    outputs: dict[str, dict[str, Any]],
    job_params: dict[str, Any],
    *,
    include_fsc: bool,
    include_logs: bool,
    events_cache: dict[str, list[Any]],
) -> dict[str, Any]:
    metrics: dict[str, Any] = {}

    if jtype in ("import_movies", "import_micrographs"):
        out = outputs.get("imported_movies") or next(
            (v for v in outputs.values() if v["type"] == "exposure"),
            None,
        )
        if out:
            s = out["summary"]
            shp = s.get("movie_blob/shape")
            if isinstance(shp, (list, tuple)):
                metrics["movie_shape"] = [int(x) for x in shp]
                if len(shp) == 3:
                    metrics["num_frames"] = int(shp[0])
            raw_ps = s.get("movie_blob/psize_A") or s.get("micrograph_blob/psize_A")
            if raw_ps is not None:
                metrics["raw_psize_A"] = _round_opt(raw_ps, 4)
            if s.get("movie_blob/format"):
                metrics["format"] = str(s["movie_blob/format"])
            if s.get("mscope_params/accel_kv") is not None:
                metrics["accel_kv"] = _round_opt(s["mscope_params/accel_kv"], 1)
            if s.get("mscope_params/cs_mm") is not None:
                metrics["cs_mm"] = _round_opt(s["mscope_params/cs_mm"], 2)
            total_dose = _round_opt(s.get("mscope_params/total_dose_e_per_A2"), 2)
            if total_dose is not None:
                metrics["total_dose_e_per_A2"] = total_dose
                nf = metrics.get("num_frames")
                if nf and nf > 0:
                    metrics["dose_per_frame_e_per_A2"] = round(total_dose / nf, 3)
            if s.get("mscope_params/phase_plate") is not None:
                metrics["phase_plate"] = bool(s["mscope_params/phase_plate"])
            if out["num_items"] is not None:
                metrics["count"] = out["num_items"]

    elif jtype == "patch_motion_correction_multi":
        out = outputs.get("micrographs")
        if out:
            s, lss = out["summary"], out["lss"]
            shp = s.get("micrograph_blob/shape")
            if isinstance(shp, (list, tuple)):
                metrics["micrograph_shape"] = [int(x) for x in shp]
            eff_ps = _round_opt(s.get("micrograph_blob/psize_A"), 4)
            if eff_ps is not None:
                metrics["effective_psize_A"] = eff_ps
            if s.get("rigid_motion/frame_start") is not None:
                metrics["frame_start"] = int(s["rigid_motion/frame_start"])
            if s.get("rigid_motion/frame_end") is not None:
                metrics["frame_end"] = int(s["rigid_motion/frame_end"])
            mm = _round_opt(lss.get("motion_total_pix_mean"), 2)
            if mm is not None:
                metrics["motion_total_pix_mean"] = mm

    elif jtype == "patch_ctf_estimation_multi":
        out = outputs.get("exposures")
        if out:
            s, lss = out["summary"], out["lss"]
            ac = _round_opt(s.get("ctf/amp_contrast"), 3)
            if ac is not None:
                metrics["amp_contrast"] = ac
            df_q = _hist_quantiles(lss.get("df_avg_A_hist"), lss.get("df_avg_A_hist_bin_edges"))
            if df_q:
                metrics["defocus_um"] = {k: round(v / 10000.0, 2) for k, v in df_q.items()}
            ctf_q = _hist_quantiles(lss.get("ctf_fit_to_A_hist"), lss.get("ctf_fit_to_A_hist_bin_edges"))
            if ctf_q:
                metrics["ctf_fit_A"] = ctf_q
            ast_q = _hist_quantiles(lss.get("df_ast_A_hist"), lss.get("df_ast_A_hist_bin_edges"))
            if ast_q:
                metrics["astigmatism_A"] = ast_q
            ice_q = _hist_quantiles(lss.get("ice_thickness_rel_hist"), lss.get("ice_thickness_rel_hist_bin_edges"))
            if ice_q:
                metrics["ice_thickness_rel"] = ice_q

    elif jtype == "curate_exposures_v2":
        acc = outputs.get("exposures_accepted", {}).get("num_items")
        rej = outputs.get("exposures_rejected", {}).get("num_items")
        total = (acc or 0) + (rej or 0) if (acc is not None and rej is not None) else None
        if acc is not None:
            metrics["accepted"] = acc
        if rej is not None:
            metrics["rejected"] = rej
        pct = _safe_pct(acc, total)
        if pct is not None:
            metrics["kept_pct"] = pct
        lss = outputs.get("exposures_accepted", {}).get("lss") or {}
        if isinstance(lss.get("threshold_stats"), dict) and lss["threshold_stats"]:
            metrics["thresholds"] = dict(lss["threshold_stats"])
        fstats_raw = lss.get("field_stats_all_exposures") or []
        fstats: dict[str, dict[str, Any]] = {}
        for item in fstats_raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            if name not in _CURATE_KEY_FIELDS:
                continue
            fstats[name] = {
                "min": _round_opt(item.get("min"), 3),
                "p0_5": _round_opt(item.get("percentile_0_5"), 3),
                "median": _round_opt(item.get("median"), 3),
                "p99_5": _round_opt(item.get("percentile_99_5"), 3),
                "max": _round_opt(item.get("max"), 3),
            }
        if fstats:
            metrics["field_stats"] = fstats

    elif jtype == "junk_detector_v1":
        lss = outputs.get("exposures", {}).get("lss") or {}
        for k in (
            "micrographs_with_junk",
            "micrographs_with_no_junk",
            "junk_area_fraction",
            "total_particles_rejected",
            "area_ratios",
        ):
            if k in lss and lss[k] is not None:
                v = lss[k]
                if k == "junk_area_fraction":
                    v = _round_opt(v, 4)
                metrics[k] = v

    elif jtype == "inspect_picks_v2":
        for dst_k, param_k in (
            ("ncc_min", "ncc_score_thresh"),
            ("power_min", "lpower_thresh_min"),
            ("power_max", "lpower_thresh_max"),
        ):
            val = _round_opt(job_params.get(param_k), 4)
            if val is not None:
                metrics[dst_k] = val
        if not all(k in metrics for k in ("ncc_min", "power_min", "power_max")) and include_logs:
            parsed = _parse_inspect_thresholds(_fetch_events(cs, puid, juid, events_cache))
            for k, v in parsed.items():
                metrics.setdefault(k, round(v, 4))

    elif jtype.startswith("extract_micrographs_"):
        p_out = outputs.get("particles")
        if p_out:
            s, lss = p_out["summary"], p_out["lss"]
            shp = s.get("blob/shape")
            if isinstance(shp, (list, tuple)) and len(shp) > 0:
                metrics["box_size_pix"] = int(shp[0])
            ps = _round_opt(s.get("blob/psize_A"), 4)
            mic_ps = _round_opt(s.get("location/micrograph_psize_A"), 4)
            if ps is not None:
                metrics["psize_A"] = ps
            if mic_ps is not None:
                metrics["micrograph_psize_A"] = mic_ps
            if ps and mic_ps and mic_ps > 0:
                metrics["downsample_factor"] = round(ps / mic_ps, 2)
            if p_out["num_items"] is not None:
                metrics["particles_extracted"] = p_out["num_items"]
            rej = outputs.get("particles_rejected", {}).get("num_items")
            if rej is not None:
                metrics["particles_rejected"] = rej
            if lss.get("junk_particles_rejected") is not None:
                metrics["junk_particles_rejected"] = int(lss["junk_particles_rejected"])

    elif jtype == "remove_duplicate_particles":
        kept = outputs.get("particles_kept", {}).get("num_items")
        rej = outputs.get("particles_rejected", {}).get("num_items")
        total = (kept or 0) + (rej or 0) if (kept is not None and rej is not None) else None
        if kept is not None:
            metrics["kept"] = kept
        if rej is not None:
            metrics["rejected"] = rej
        pct = _safe_pct(kept, total)
        if pct is not None:
            metrics["kept_pct"] = pct

    elif jtype == "class_2D_new":
        ca = outputs.get("class_averages", {}).get("num_items")
        pt = outputs.get("particles", {})
        if ca is not None:
            metrics["num_classes"] = ca
        if pt.get("num_items") is not None:
            metrics["particles"] = pt["num_items"]
        ess = _round_opt((pt.get("lss") or {}).get("mean_class_ESS"), 2)
        if ess is not None:
            metrics["mean_class_ess"] = ess

    elif jtype == "select_2D":
        cs_sel = outputs.get("templates_selected", {}).get("num_items")
        cs_exc = outputs.get("templates_excluded", {}).get("num_items")
        p_sel = outputs.get("particles_selected", {}).get("num_items")
        p_exc = outputs.get("particles_excluded", {}).get("num_items")
        total_p = (p_sel or 0) + (p_exc or 0) if (p_sel is not None and p_exc is not None) else None
        if cs_sel is not None:
            metrics["classes_selected"] = cs_sel
        if cs_exc is not None:
            metrics["classes_excluded"] = cs_exc
        if p_sel is not None:
            metrics["particles_selected"] = p_sel
        if p_exc is not None:
            metrics["particles_excluded"] = p_exc
        pct = _safe_pct(p_sel, total_p)
        if pct is not None:
            metrics["kept_pct"] = pct

    elif jtype == "homo_abinit":
        classes, box_size, psize_A = _extract_class_list(outputs, include_fsc=False)
        if classes:
            metrics["classes"] = classes
        if box_size is not None:
            metrics["box_size_pix"] = box_size
        if psize_A is not None:
            metrics["psize_A"] = psize_A
        v0_lss = outputs.get("volume_class_0", {}).get("lss") or {}
        if v0_lss.get("num_iters") is not None:
            metrics["num_iters"] = int(v0_lss["num_iters"])

    elif jtype == "hetero_refine":
        classes, box_size, psize_A = _extract_class_list(outputs, include_fsc=include_fsc)
        if classes:
            metrics["classes"] = classes
        if box_size is not None:
            metrics["box_size_pix"] = box_size
        if psize_A is not None:
            metrics["psize_A"] = psize_A

    elif jtype == "class_3D":
        classes, box_size, psize_A = _extract_class_list(outputs, include_fsc=False)
        if classes:
            metrics["classes"] = classes
        if box_size is not None:
            metrics["box_size_pix"] = box_size
        if psize_A is not None:
            metrics["psize_A"] = psize_A

    elif jtype == "rebalance_3D":
        kept = outputs.get("particles_rebalanced", {}).get("num_items")
        exc = outputs.get("particles_excluded", {}).get("num_items")
        total = (kept or 0) + (exc or 0) if (kept is not None and exc is not None) else None
        if kept is not None:
            metrics["particles_rebalanced"] = kept
        if exc is not None:
            metrics["particles_excluded"] = exc
        pct = _safe_pct(kept, total)
        if pct is not None:
            metrics["kept_pct"] = pct

    elif jtype == "ctf_refine_global":
        lss = outputs.get("particles", {}).get("lss") or {}
        if lss.get("num_groups") is not None:
            metrics["num_groups"] = int(lss["num_groups"])
        aberration_flags = {
            k: bool(job_params[k])
            for k in (
                "crg_do_tilt",
                "crg_do_trefoil",
                "crg_do_spherical",
                "crg_do_tetra",
                "crg_do_anisomag",
            )
            if k in job_params and job_params[k] is not None
        }
        if aberration_flags:
            metrics["aberrations"] = aberration_flags

    elif jtype == "ctf_refine_local":
        lss = outputs.get("particles", {}).get("lss") or {}
        df_q = _hist_quantiles(lss.get("df_change_A_hist"), lss.get("df_change_A_hist_bin_edges"))
        if df_q:
            metrics["df_change_A"] = df_q

    elif jtype == "reference_motion_correction":
        if job_params.get("max_processing_stage") is not None:
            metrics["max_stage"] = int(job_params["max_processing_stage"])
        kept = outputs.get("particles_0", {}).get("num_items")
        if kept is None:
            kept = outputs.get("particles", {}).get("num_items")
        rej = outputs.get("particles_rejected_0", {}).get("num_items")
        if rej is None:
            rej = outputs.get("particles_rejected", {}).get("num_items")
        if kept is not None:
            metrics["particles_kept"] = kept
        if rej is not None:
            metrics["particles_rejected"] = rej
        has_hp_out = "hyperparameters" in outputs
        stage_val = job_params.get("max_processing_stage")
        if include_logs and (has_hp_out or (stage_val is not None and int(stage_val) <= 3)):
            evs = _fetch_events(cs, puid, juid, events_cache)
            try:
                h1, h2, h3 = parse_rbmc_hyperparams(_event_texts(evs))
                metrics["fitted_hyperparams"] = {"h1": h1, "h2": h2, "h3": h3}
            except RuntimeError:
                pass

    elif jtype == "orientation_diagnostics":
        lss = outputs.get("volume_3DFSC", {}).get("lss") or {}
        for k in (
            "cfar",
            "tfar",
            "scf_star",
            "scf_pct_empty",
            "cfsc_worst_A",
            "cfsc_best_A",
            "cfsc_mean_A",
            "tfsc_worst_A",
            "tfsc_best_A",
            "tfsc_mean_A",
        ):
            rv = _round_opt(lss.get(k), 4 if k in ("cfar", "tfar", "scf_star") else 2)
            if rv is not None:
                metrics[k] = rv

    elif jtype == "local_resolution":
        if include_logs:
            lr = _parse_local_res_events(_fetch_events(cs, puid, juid, events_cache))
            if lr:
                metrics.update(lr)
        thr = _round_opt(job_params.get("locres_fsc_thresh"), 3)
        metrics["fsc_thresh"] = thr if thr is not None else 0.143

    # Refinement / reconstruction FSC extraction (covers known types + any future type with fsc_info)
    v_out = outputs.get("volume")
    v_lss = v_out["lss"] if v_out else {}
    has_fsc_info = isinstance(v_lss.get("fsc_info_best"), dict) or isinstance(v_lss.get("fsc_info"), dict)
    if include_fsc and (jtype in _REFINEMENT_TYPES or has_fsc_info):
        fsc_src = v_lss.get("fsc_info_best") or v_lss.get("fsc_info")
        if isinstance(fsc_src, dict):
            metrics.update(_extract_fsc_from_dict(fsc_src))
        bf = _round_opt(v_lss.get("guinier_bfactor"), 2)
        if bf is not None and bf != 0:
            metrics["guinier_bfactor_A2"] = bf
        cfar = _round_opt(v_lss.get("cfar"), 4)
        if cfar is not None:
            metrics["cfar"] = cfar
        ext = _round_opt(v_lss.get("extent"), 2)
        if ext is not None:
            metrics["extent_A"] = ext
        if not metrics.get("fsc_0143") and include_logs:
            fb = _parse_fsc_from_events(cs, _fetch_events(cs, puid, juid, events_cache))
            for k, v in fb.items():
                metrics.setdefault(k, v)

    return metrics


def _get_symmetry(jtype: str, key_params: dict[str, Any], non_default: dict[str, Any]) -> str | None:
    for k in ("refine_symmetry", "abinit_symmetry", "multirefine_symmetry", "class3D_symmetry", "od_scf_sym"):
        if k in key_params:
            return str(key_params[k])
        if k in non_default:
            return str(non_default[k])
    if jtype in _REFINEMENT_TYPES:
        return "C1"
    return None


def _collect_ancestors(uid: str, parents_map: dict[str, set[str]]) -> set[str]:
    """Return strict ancestor UIDs for `uid` (cycle-safe)."""
    seen: set[str] = set()
    q: deque[str] = deque(parents_map.get(uid, set()))
    while q:
        cur = q.popleft()
        if cur == uid or cur in seen:
            continue
        seen.add(cur)
        for par in parents_map.get(cur, set()):
            if par != uid and par not in seen:
                q.append(par)
    return seen


def _build_paper_summary(
    exported_jobs: list[dict[str, Any]],
    versions: list[str],
    final_map_uids: list[str],
    children_map: dict[str, set[str]],
    exported_by_uid: dict[str, dict[str, Any]],
    parents_map: dict[str, set[str]] | None = None,
) -> dict[str, Any]:
    pmap = (
        parents_map
        if parents_map is not None
        else {j["uid"]: set(j.get("parents") or []) for j in exported_jobs}
    )
    imports: list[dict[str, Any]] = []
    total_movies = 0
    for j in exported_jobs:
        if j["type"] in ("import_movies", "import_micrographs"):
            m = j["metrics"]
            cnt = int(m.get("count") or 0)
            total_movies += cnt
            entry: dict[str, Any] = {"job": j["uid"], "type": j["type"], "count": cnt}
            for k in ("format", "movie_shape", "num_frames", "raw_psize_A", "accel_kv", "cs_mm", "total_dose_e_per_A2", "dose_per_frame_e_per_A2", "phase_plate"):
                if k in m:
                    entry[k] = m[k]
            imports.append(entry)

    first_imp = imports[0] if imports else {}
    motion_job = next((j for j in exported_jobs if j["type"] == "patch_motion_correction_multi"), None)
    ctf_job = next((j for j in exported_jobs if j["type"] == "patch_ctf_estimation_multi"), None)
    curate_job = next((j for j in exported_jobs if j["type"] == "curate_exposures_v2"), None)
    junk_job = next((j for j in exported_jobs if j["type"] == "junk_detector_v1"), None)

    defocus_range_um: dict[str, Any] | None = None
    if curate_job and isinstance((curate_job["metrics"].get("field_stats") or {}).get("defocus_avg"), dict):
        davg = curate_job["metrics"]["field_stats"]["defocus_avg"]
        # Normalize Å -> μm if magnitude > 100
        scale = 10000.0 if (davg.get("median") or davg.get("max") or 0) > 100 else 1.0
        defocus_range_um = {
            "source_job": curate_job["uid"],
            "min": round(davg["min"] / scale, 2) if davg.get("min") is not None else None,
            "p0_5": round(davg["p0_5"] / scale, 2) if davg.get("p0_5") is not None else None,
            "median": round(davg["median"] / scale, 2) if davg.get("median") is not None else None,
            "p99_5": round(davg["p99_5"] / scale, 2) if davg.get("p99_5") is not None else None,
            "max": round(davg["max"] / scale, 2) if davg.get("max") is not None else None,
        }
    elif ctf_job and ctf_job["metrics"].get("defocus_um"):
        dq = ctf_job["metrics"]["defocus_um"]
        defocus_range_um = {"source_job": ctf_job["uid"], **dq}

    curation: dict[str, Any] | None = None
    if curate_job:
        cm = curate_job["metrics"]
        curation = {
            "source_job": curate_job["uid"],
            "accepted": cm.get("accepted"),
            "rejected": cm.get("rejected"),
            "kept_pct": cm.get("kept_pct"),
            "thresholds": cm.get("thresholds", {}),
        }

    junk_summary: dict[str, Any] | None = None
    if junk_job:
        junk_summary = {"source_job": junk_job["uid"], **junk_job["metrics"]}

    acquisition: dict[str, Any] = {
        "total_movies": total_movies if imports else None,
        "imports": imports,
        "movie_format": first_imp.get("format"),
        "movie_shape": first_imp.get("movie_shape"),
        "num_frames": first_imp.get("num_frames"),
        "voltage_kv": first_imp.get("accel_kv"),
        "cs_mm": first_imp.get("cs_mm"),
        "amp_contrast": ctf_job["metrics"].get("amp_contrast") if ctf_job else None,
        "total_dose_e_per_A2": first_imp.get("total_dose_e_per_A2"),
        "dose_per_frame_e_per_A2": first_imp.get("dose_per_frame_e_per_A2"),
        "raw_pixel_size_A": first_imp.get("raw_psize_A"),
        "effective_pixel_size_A": motion_job["metrics"].get("effective_psize_A") if motion_job else None,
        "defocus_range_um": defocus_range_um,
        "curation": curation,
        "junk_detection": junk_summary,
    }

    # Particles funnel (prefer main lineage so sibling comparisons do not pollute summary)
    funnel_jobs = [j for j in exported_jobs if j.get("in_main_lineage", True)] or exported_jobs
    picked_jobs = [j for j in funnel_jobs if j["type"] in _FUNNEL_PICKER_TYPES]
    picker_ancestors = {pj["uid"]: _collect_ancestors(pj["uid"], pmap) for pj in picked_jobs}
    all_picker_uids = {pj["uid"] for pj in picked_jobs}

    def _picker_entry(pj: dict[str, Any]) -> dict[str, Any]:
        return {
            "job": pj["uid"],
            "type": pj["type"],
            "count": pj["outputs"].get("particles"),
            "micrographs": pj["outputs"].get("micrographs"),
        }

    bootstrap_picker_jobs: list[dict[str, Any]] = []
    primary_picker_jobs: list[dict[str, Any]] = []
    for pj in picked_jobs:
        uid = pj["uid"]
        if any(uid in picker_ancestors[other_uid] for other_uid in all_picker_uids if other_uid != uid):
            bootstrap_picker_jobs.append(pj)
        else:
            primary_picker_jobs.append(pj)
    if not primary_picker_jobs and picked_jobs:
        primary_picker_jobs = list(picked_jobs)
        bootstrap_picker_jobs = []

    bootstrap_picked = [_picker_entry(pj) for pj in bootstrap_picker_jobs]
    initial_picked: dict[str, Any] | None = None
    if len(primary_picker_jobs) == 1:
        initial_picked = _picker_entry(primary_picker_jobs[0])
    elif len(primary_picker_jobs) > 1:
        primary_dicts = [_picker_entry(pj) for pj in primary_picker_jobs]
        best = max(primary_dicts, key=lambda d: int(d.get("count") or 0))
        counts = [int(d["count"]) for d in primary_dicts if d.get("count") is not None]
        initial_picked = {
            "job": best["job"],
            "type": best["type"],
            "count": sum(counts) if counts else best.get("count"),
            "micrographs": best.get("micrographs"),
            "jobs": primary_dicts,
        }

    extract_jobs = [j for j in funnel_jobs if j["type"].startswith("extract_micrographs_")]
    primary_picker_anc_union: set[str] = set()
    for pj in primary_picker_jobs:
        primary_picker_anc_union |= picker_ancestors.get(pj["uid"], set())

    def _extract_entry(ej: dict[str, Any]) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "job": ej["uid"],
            "particles": ej["metrics"].get("particles_extracted"),
            "box_size_pix": ej["metrics"].get("box_size_pix"),
            "psize_A": ej["metrics"].get("psize_A"),
        }
        mics = ej["outputs"].get("micrographs")
        if mics is not None:
            entry["micrographs"] = mics
        return entry

    bootstrap_extract_jobs: list[dict[str, Any]] = []
    primary_extract_jobs: list[dict[str, Any]] = []
    for ej in extract_jobs:
        if ej["uid"] in primary_picker_anc_union:
            bootstrap_extract_jobs.append(ej)
        else:
            primary_extract_jobs.append(ej)
    if not primary_extract_jobs and extract_jobs:
        primary_extract_jobs = list(extract_jobs)
        bootstrap_extract_jobs = []

    bootstrap_extracted = [_extract_entry(ej) for ej in bootstrap_extract_jobs]
    initial_extracted: dict[str, Any] | None = None
    reextracted: list[dict[str, Any]] = []
    if primary_extract_jobs:
        ej0 = primary_extract_jobs[0]
        initial_extracted = _extract_entry(ej0)
        base_box = ej0["metrics"].get("box_size_pix") or 0
        base_ps = ej0["metrics"].get("psize_A") or 1e9
        base_uid = ej0["uid"]
        parallel_init: list[dict[str, Any]] = [initial_extracted]
        for ej in primary_extract_jobs[1:]:
            eb = ej["metrics"].get("box_size_pix") or 0
            ep = ej["metrics"].get("psize_A") or 1e9
            is_desc = base_uid in _collect_ancestors(ej["uid"], pmap)
            if eb > base_box or ep < base_ps or is_desc:
                reextracted.append(_extract_entry(ej))
            else:
                parallel_init.append(_extract_entry(ej))
        if len(parallel_init) > 1:
            ptcl_counts = [int(d["particles"]) for d in parallel_init if d.get("particles") is not None]
            initial_extracted = {
                **initial_extracted,
                "particles": sum(ptcl_counts) if ptcl_counts else initial_extracted.get("particles"),
                "jobs": parallel_init,
            }

    # Final maps
    final_maps: list[dict[str, Any]] = []
    for uid in final_map_uids:
        j = exported_by_uid.get(uid)
        if not j:
            continue
        m = j["metrics"]
        n_particles = j["outputs"].get("particles")
        if n_particles is None:
            for k in ("particles_0", "particles_kept"):
                if k in j["outputs"]:
                    n_particles = j["outputs"][k]
                    break
        loc_res = None
        ori_diag = None
        for cid in sorted(children_map.get(uid, set()), key=_job_sort_key):
            cj = exported_by_uid.get(cid)
            if not cj:
                continue
            if cj["type"] == "local_resolution" and loc_res is None:
                loc_res = {"job": cj["uid"], **cj["metrics"]}
            elif cj["type"] == "orientation_diagnostics" and ori_diag is None:
                ori_diag = {"job": cj["uid"], **cj["metrics"]}

        final_maps.append(
            {
                "job": j["uid"],
                "type": j["type"],
                "title": j["title"],
                "workspace_uids": j["workspace_uids"],
                "is_final_result": j["is_final_result"],
                "particles": n_particles,
                "symmetry": _get_symmetry(j["type"], j["key_params"], j["non_default_params"]),
                "box_size_pix": m.get("box_size_pix"),
                "pixel_size_A": m.get("psize_A"),
                "fsc_0143": m.get("fsc_0143", {}),
                "fsc_05": m.get("fsc_05", {}),
                "guinier_bfactor_A2": m.get("guinier_bfactor_A2"),
                "cfar": m.get("cfar"),
                "local_resolution": loc_res,
                "orientation_diagnostics": ori_diag,
            }
        )

    return {
        "software": {"name": "CryoSPARC", "versions": versions},
        "acquisition": acquisition,
        "particles_funnel": {
            "bootstrap_picked": bootstrap_picked,
            "bootstrap_extracted": bootstrap_extracted,
            "initial_picked": initial_picked,
            "initial_extracted": initial_extracted,
            "reextracted": reextracted,
        },
        "final_maps": final_maps,
    }


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "_", text.strip().lower()).strip("_")
    return s[:48] or "figure"


def _select_publication_assets(jtype: str, events: list[Any]) -> list[tuple[str, str, str]]:
    """Return [(slug, fileid, ext), ...] for the latest occurrence of each key publication plot."""
    chosen: dict[str, list[tuple[str, str]]] = {}

    def _record(slug: str, imgfiles: Any, allowed_exts: tuple[str, ...]) -> None:
        items: list[tuple[str, str]] = []
        for imf in imgfiles or []:
            fid, ft = _imgfile_info(imf)
            if fid and ft in allowed_exts:
                items.append((fid, ft))
        if items:
            chosen[slug] = items

    for ev in events:
        if getattr(ev, "type", None) != "image":
            continue
        title = str(getattr(ev, "text", "") or "").strip()
        tl = title.lower()
        imgfiles = getattr(ev, "imgfiles", None) or []

        if jtype == "select_2D":
            if title.startswith("Selected "):
                _record("selected_2d_classes", imgfiles, ("pdf", "png"))
        elif jtype in _REFINEMENT_TYPES:
            if tl.startswith("fsc iteration"):
                if "auto-tightening" in tl:
                    _record("fsc_autotight", imgfiles, ("pdf", "png", "txt"))
                else:
                    _record("fsc_raw", imgfiles, ("pdf", "png", "txt"))
            elif "viewing direction distribution" in tl:
                _record("viewing_direction", imgfiles, ("pdf", "png", "bld"))
            elif tl.startswith("cfscs"):
                _record("cfscs", imgfiles, ("pdf", "png"))
            elif tl.startswith("guinier plot"):
                _record("guinier_plot", imgfiles, ("pdf", "png"))
        elif jtype == "local_resolution":
            if "local resolution map" in tl:
                _record("local_res_map", imgfiles, ("pdf", "png"))
            elif "local resolution values histogram" in tl:
                _record("local_res_hist", imgfiles, ("pdf", "png"))
        elif jtype == "orientation_diagnostics":
            if "viewing direction distribution" in tl:
                _record("viewing_direction", imgfiles, ("pdf", "png"))
            elif "3dfsc volume central slices" in tl:
                _record("3dfsc_slices", imgfiles, ("pdf", "png"))
            elif "fourier sampling" in tl:
                _record("fourier_sampling", imgfiles, ("pdf", "png"))

    # Prefer auto-tight FSC over raw FSC if both exist
    if "fsc_autotight" in chosen and "fsc_raw" in chosen:
        chosen.pop("fsc_raw", None)

    out: list[tuple[str, str, str]] = []
    for slug, items in chosen.items():
        for fid, ext in items:
            out.append((slug, fid, ext))
    return out


def _export_figures(
    cs: Any,
    puid: str,
    target_jobs: list[dict[str, Any]],
    figures_dir: Path,
    events_cache: dict[str, list[Any]],
) -> list[dict[str, Any]]:
    figures_dir.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, Any]] = []
    for j in target_jobs:
        juid = j["uid"]
        jtype = j["type"]
        evs = _fetch_events(cs, puid, juid, events_cache)
        assets = _select_publication_assets(jtype, evs)
        if not assets:
            continue
        job_dir = figures_dir / juid
        job_dir.mkdir(parents=True, exist_ok=True)
        for slug, fid, ext in assets:
            fname = f"{_slugify(slug)}.{ext}"
            out_path = job_dir / fname
            try:
                buf = io.BytesIO()
                cs.download_asset(fid, buf)
                data = buf.getvalue()
                out_path.write_bytes(data)
                manifest.append(
                    {
                        "job": juid,
                        "type": jtype,
                        "plot": slug,
                        "format": ext,
                        "path": str(out_path),
                        "bytes": len(data),
                    }
                )
            except Exception as exc:
                manifest.append(
                    {
                        "job": juid,
                        "type": jtype,
                        "plot": slug,
                        "format": ext,
                        "error": mask_secret(str(exc))[:160],
                    }
                )
    return manifest


def export_project(
    cfg: CsctlConfig,
    project_uid: str,
    *,
    workspaces: list[str] | None = None,
    final_jobs: list[str] | None = None,
    final_only: bool = False,
    include_siblings: bool = False,
    all_statuses: bool = False,
    include_fsc: bool = True,
    include_logs: bool = True,
    figures_dir: str | Path | None = None,
    figures_jobs: list[str] | None = None,
    redact_paths: bool = False,
) -> dict[str, Any]:
    """Read-only export of a CryoSPARC project/workspace DAG, non-default params, and paper stats."""
    puid = project_uid.upper()
    ws_filter = _normalize_uids(workspaces, "W")
    final_filter = _normalize_uids(final_jobs, "J")
    fig_filter = _normalize_uids(figures_jobs, "J")

    cs = connect_cryosparc(cfg.instance, timeout=max(cfg.instance.timeout, 30))
    proj = cs.find_project(puid)
    proj_model = proj.model
    all_jobs = list(proj.find_jobs())
    all_workspaces = list(proj.find_workspaces())
    reg_list = _load_job_register_specs(cs, puid)
    reg_by_type = {str(s.get("type")): s for s in reg_list if s.get("type")}

    # Build in-memory job & graph lookup (no per-job API round trips)
    jobs_by_uid: dict[str, Any] = {str(j.uid).upper(): j for j in all_jobs}
    inputs_map: dict[str, dict[str, list[dict[str, Any]]]] = {}
    parents_map: dict[str, set[str]] = {}
    children_map: dict[str, set[str]] = {u: set() for u in jobs_by_uid}

    for uid, j in jobs_by_uid.items():
        inps, pars = _extract_inputs_and_parents(j.model)
        inputs_map[uid] = inps
        parents_map[uid] = pars
        for ch in getattr(j.model, "children", None) or []:
            if ch:
                c_uid = str(ch).upper()
                children_map.setdefault(uid, set()).add(c_uid)
        for p in pars:
            children_map.setdefault(p, set()).add(uid)

    def _is_status_ok(uid: str) -> bool:
        if all_statuses:
            return True
        j = jobs_by_uid.get(uid)
        return bool(j is not None and j.status in _ELIGIBLE_STATUSES)

    def _in_ws(uid: str) -> bool:
        if not ws_filter:
            return True
        j = jobs_by_uid.get(uid)
        if j is None:
            return False
        j_ws = {str(w).upper() for w in (getattr(j.model, "workspace_uids", None) or [])}
        return bool(j_ws & set(ws_filter))

    # Validate explicit --final UIDs
    if final_filter:
        missing = [u for u in final_filter if u not in jobs_by_uid]
        if missing:
            raise ValueError(f"Final job(s) not found in {puid}: {', '.join(missing)}")

    # Determine selection set & lineage markings
    candidate_uids = {u for u in jobs_by_uid if _is_status_ok(u) and _in_ws(u)}
    target_final_uids: list[str] = []
    if final_filter:
        target_final_uids = list(final_filter)
    elif final_only:
        target_final_uids = sorted(
            [u for u in candidate_uids if bool(getattr(jobs_by_uid[u].model, "is_final_result", False))],
            key=_job_sort_key,
        )
        if not target_final_uids:
            raise ValueError(
                f"No jobs marked is_final_result=True found in {puid}"
                + (f" (workspaces={','.join(ws_filter)})" if ws_filter else "")
                + ". Pass --final J# explicitly."
            )

    main_lineage_uids: set[str] = set()
    diagnostic_uids: set[str] = set()
    selected_uids: set[str] = set()

    if target_final_uids:
        # Backward BFS over parents to collect the full spine (retaining cross-workspace ancestors)
        q: deque[str] = deque(target_final_uids)
        while q:
            cur = q.popleft()
            if cur in main_lineage_uids or cur not in jobs_by_uid:
                continue
            main_lineage_uids.add(cur)
            for par in parents_map.get(cur, set()):
                if par in jobs_by_uid and par not in main_lineage_uids:
                    q.append(par)
        selected_uids |= main_lineage_uids

        # Auto-include direct diagnostic descendants of target final jobs
        for tgt in target_final_uids:
            for ch in children_map.get(tgt, set()):
                if ch not in jobs_by_uid or not _is_status_ok(ch):
                    continue
                if jobs_by_uid[ch].type in _DIAGNOSTIC_TYPES:
                    diagnostic_uids.add(ch)
                    selected_uids.add(ch)

        if include_siblings:
            sibling_uids: set[str] = set()
            for u in list(main_lineage_uids):
                for par in parents_map.get(u, set()):
                    for ch in children_map.get(par, set()):
                        if ch in main_lineage_uids or ch in diagnostic_uids:
                            continue
                        if ch in jobs_by_uid and _is_status_ok(ch):
                            sibling_uids.add(ch)
            selected_uids |= sibling_uids
    else:
        selected_uids = set(candidate_uids)
        main_lineage_uids = set(candidate_uids)

    ordered_uids = sorted(selected_uids, key=_job_sort_key)
    events_cache: dict[str, list[Any]] = {}
    exported_jobs: list[dict[str, Any]] = []
    versions_set: set[str] = set()

    for uid in ordered_uids:
        j = jobs_by_uid[uid]
        m = j.model
        jtype = str(j.type)
        ver = str(getattr(m, "version", "") or getattr(m, "version_created", "") or "")
        if ver:
            versions_set.add(ver)

        started_at = getattr(m, "started_at", None)
        completed_at = getattr(m, "completed_at", None)
        duration_s: float | None = None
        if isinstance(started_at, datetime) and isinstance(completed_at, datetime):
            duration_s = round((completed_at - started_at).total_seconds(), 1)

        raw_params: dict[str, Any] = {}
        try:
            raw_params = m.spec.params.model_dump()
        except Exception:
            pass
        non_default_params, key_params = _diff_params(
            raw_params,
            reg_by_type.get(jtype),
            redact_paths=redact_paths,
        )

        outputs_raw = _extract_outputs_raw(m)
        outputs_counts = {
            k: v["num_items"]
            for k, v in outputs_raw.items()
            if v["num_items"] is not None
        }
        metrics = _extract_job_metrics(
            cs,
            puid,
            uid,
            jtype,
            outputs_raw,
            raw_params,
            include_fsc=include_fsc,
            include_logs=include_logs,
            events_cache=events_cache,
        )

        in_main = uid in main_lineage_uids
        if uid in diagnostic_uids and not in_main:
            role = "diagnostic"
        elif in_main:
            role = "main"
        else:
            role = "sibling"

        exported_jobs.append(
            {
                "uid": uid,
                "type": jtype,
                "status": str(j.status),
                "title": str(getattr(m, "title", "") or ""),
                "description": str(getattr(m, "description", "") or ""),
                "workspace_uids": sorted(str(w).upper() for w in (getattr(m, "workspace_uids", None) or [])),
                "version": ver,
                "is_final_result": bool(getattr(m, "is_final_result", False)),
                "in_main_lineage": in_main,
                "role": role,
                "duration_s": duration_s,
                "parents": sorted(p for p in parents_map.get(uid, set()) if p in selected_uids),
                "inputs": inputs_map.get(uid, {}),
                "outputs": outputs_counts,
                "key_params": key_params,
                "non_default_params": non_default_params,
                "metrics": metrics,
            }
        )

    exported_by_uid = {j["uid"]: j for j in exported_jobs}

    # Resolve final_map_uids for paper_summary
    if target_final_uids:
        final_map_uids = [u for u in target_final_uids if u in exported_by_uid]
    else:
        marked = [j["uid"] for j in exported_jobs if j["is_final_result"]]
        if marked:
            final_map_uids = marked
        else:
            final_map_uids = [j["uid"] for j in exported_jobs if j["type"] in _REFINEMENT_TYPES]

    versions = sorted(versions_set)
    paper_summary = _build_paper_summary(
        exported_jobs,
        versions,
        final_map_uids,
        children_map,
        exported_by_uid,
        parents_map=parents_map,
    )

    # Optional publication figures download (API-only via download_asset)
    figures_manifest: list[dict[str, Any]] = []
    if figures_dir:
        fig_target_uids: set[str] = set()
        if fig_filter:
            fig_target_uids = {u for u in fig_filter if u in exported_by_uid}
        else:
            for fuid in final_map_uids:
                fig_target_uids.add(fuid)
                # Direct diagnostic descendants
                for ch in children_map.get(fuid, set()):
                    if ch in exported_by_uid and exported_by_uid[ch]["type"] in ("local_resolution", "orientation_diagnostics"):
                        fig_target_uids.add(ch)
                # Ancestor select_2D jobs
                q_anc: deque[str] = deque([fuid])
                seen_anc: set[str] = set()
                while q_anc:
                    cur = q_anc.popleft()
                    if cur in seen_anc:
                        continue
                    seen_anc.add(cur)
                    if cur in exported_by_uid and exported_by_uid[cur]["type"] == "select_2D":
                        fig_target_uids.add(cur)
                    for par in parents_map.get(cur, set()):
                        if par in exported_by_uid and par not in seen_anc:
                            q_anc.append(par)

        fig_targets = [exported_by_uid[u] for u in sorted(fig_target_uids, key=_job_sort_key)]
        figures_manifest = _export_figures(
            cs,
            puid,
            fig_targets,
            Path(figures_dir).expanduser(),
            events_cache,
        )

    # Workspaces metadata
    ws_rows: list[dict[str, Any]] = []
    for w in all_workspaces:
        wm = _dump(w.model)
        wuid = str(w.uid).upper()
        if ws_filter and wuid not in ws_filter:
            continue
        groups_out = []
        for g in wm.get("groups") or []:
            gd = _dump(g)
            groups_out.append(
                {
                    "title": gd.get("title", ""),
                    "description": gd.get("description") or "",
                    "jobs": gd.get("jobs") or [],
                }
            )
        ws_rows.append(
            {
                "uid": wuid,
                "title": str(w.title or ""),
                "description": str(wm.get("description") or ""),
                "groups": groups_out,
            }
        )

    proj_dir_raw = str(getattr(proj_model, "project_dir", "") or str(proj.dir))
    proj_params_raw = _dump(getattr(proj_model, "project_params_pdef", None) or {})
    proj_dir_out = _redact_path_str(proj_dir_raw, is_dir=True) if redact_paths else proj_dir_raw
    proj_params_out = _redact_project_params(proj_params_raw) if redact_paths else proj_params_raw

    return {
        "schema_version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "project": {
            "uid": puid,
            "title": str(getattr(proj, "title", "") or ""),
            "description": str(getattr(proj_model, "description", "") or ""),
            "dir": proj_dir_out,
            "versions": versions,
            "project_params": proj_params_out,
        },
        "selection": {
            "workspaces": ws_filter,
            "final_jobs": final_filter,
            "final_only": final_only,
            "include_siblings": include_siblings,
            "all_statuses": all_statuses,
            "include_fsc": include_fsc,
            "include_logs": include_logs,
            "redact_paths": redact_paths,
            "total_project_jobs": len(all_jobs),
            "exported_jobs": len(exported_jobs),
        },
        "workspaces": ws_rows,
        "paper_summary": paper_summary,
        "jobs": exported_jobs,
        "figures": figures_manifest,
    }


def _fmt_num(val: Any, suffix: str = "") -> str:
    if val is None or val == "":
        return "-"
    if isinstance(val, int) and not isinstance(val, bool):
        return f"{val:,}{suffix}"
    if isinstance(val, float):
        return f"{val:g}{suffix}"
    return f"{val}{suffix}"


def format_export_markdown(data: dict[str, Any]) -> str:
    """Render an export_project() payload into concise, high-signal Markdown."""
    proj = data["project"]
    sel = data["selection"]
    ps = data["paper_summary"]
    acq = ps["acquisition"]
    lines: list[str] = []

    lines.append(f"# CryoSPARC Project Export: {proj['uid']} — {proj['title'] or '(untitled)'}")
    lines.append("")
    if proj.get("description"):
        lines.append(f"> {proj['description']}")
        lines.append("")
    vers = ", ".join(proj.get("versions") or []) or "-"
    lines.append(f"- **CryoSPARC version(s)**: {vers}")
    lines.append(f"- **Project dir**: `{proj.get('dir') or '-'}`")
    lines.append(
        f"- **Exported**: {sel['exported_jobs']} / {sel['total_project_jobs']} jobs "
        f"(workspaces={','.join(sel['workspaces']) or 'all'}, "
        f"final={','.join(sel['final_jobs']) or ('auto' if sel['final_only'] else 'all')}, "
        f"siblings={sel['include_siblings']}, redact_paths={sel['redact_paths']})"
    )
    if proj.get("project_params"):
        pp_s = ", ".join(f"`{k}={v}`" for k, v in proj["project_params"].items())
        lines.append(f"- **Project defaults**: {pp_s}")

    if data.get("workspaces"):
        lines.append("")
        lines.append("## Workspaces")
        for w in data["workspaces"]:
            desc = f" — {w['description']}" if w.get("description") else ""
            lines.append(f"- **{w['uid']}** {w['title']}{desc}")
            for g in w.get("groups") or []:
                lines.append(f"  - Group *{g['title']}*: {', '.join(g.get('jobs') or [])}")

    # Paper summary
    lines.append("")
    lines.append("## Paper Summary (CNS Table 1 & Methods Fact Sheet)")
    lines.append("")
    lines.append("### Data Collection & Preprocessing")
    lines.append("| Field | Value |")
    lines.append("| :--- | :--- |")
    lines.append(f"| Movies imported | {_fmt_num(acq.get('total_movies'))} |")
    if acq.get("movie_format") or acq.get("movie_shape"):
        lines.append(f"| Format / shape | `{acq.get('movie_format') or '-'}` / `{acq.get('movie_shape') or '-'}` ({_fmt_num(acq.get('num_frames'))} frames) |")
    lines.append(f"| Voltage / Cs / Amp contrast | {_fmt_num(acq.get('voltage_kv'), ' kV')} / {_fmt_num(acq.get('cs_mm'), ' mm')} / {_fmt_num(acq.get('amp_contrast'))} |")
    lines.append(f"| Total dose (per frame) | {_fmt_num(acq.get('total_dose_e_per_A2'), ' e-/A^2')} ({_fmt_num(acq.get('dose_per_frame_e_per_A2'), ' e-/A^2/frame')}) |")
    lines.append(f"| Pixel size (raw / effective) | {_fmt_num(acq.get('raw_pixel_size_A'), ' A')} / {_fmt_num(acq.get('effective_pixel_size_A'), ' A')} |")
    dfr = acq.get("defocus_range_um")
    if dfr:
        lines.append(
            f"| Defocus range ({dfr.get('source_job', '-')}) | "
            f"{_fmt_num(dfr.get('min'))} to {_fmt_num(dfr.get('max'))} um (median {_fmt_num(dfr.get('median'))} um) |"
        )
    cur = acq.get("curation")
    if cur:
        thr_s = ", ".join(f"{k}={v}" for k, v in (cur.get("thresholds") or {}).items()) or "-"
        lines.append(
            f"| Curated exposures ({cur.get('source_job', '-')}) | "
            f"{_fmt_num(cur.get('accepted'))} kept / {_fmt_num(cur.get('rejected'))} rejected "
            f"({_fmt_num(cur.get('kept_pct'), '%')}); thresholds: {thr_s} |"
        )
    pf = ps.get("particles_funnel") or {}
    for bp in pf.get("bootstrap_picked") or []:
        mics_s = f" ({_fmt_num(bp.get('micrographs'))} micrographs)" if bp.get("micrographs") is not None else ""
        lines.append(
            f"| Template/bootstrap picked ({bp['job']}, `{bp['type']}`) | {_fmt_num(bp.get('count'))}{mics_s} |"
        )
    if pf.get("initial_picked"):
        ip = pf["initial_picked"]
        if ip.get("jobs"):
            sub_s = ", ".join(f"{p['job']}: {_fmt_num(p.get('count'))}" for p in ip["jobs"])
            lines.append(
                f"| Initial picked ({ip['job']}, `{ip['type']}`) | {_fmt_num(ip.get('count'))} ({sub_s}) |"
            )
        else:
            mics_s = f" ({_fmt_num(ip.get('micrographs'))} micrographs)" if ip.get("micrographs") is not None else ""
            lines.append(f"| Initial picked ({ip['job']}, `{ip['type']}`) | {_fmt_num(ip.get('count'))}{mics_s} |")
    if pf.get("initial_extracted"):
        ie = pf["initial_extracted"]
        lines.append(
            f"| Initial extracted ({ie['job']}) | {_fmt_num(ie.get('particles'))} "
            f"(box {_fmt_num(ie.get('box_size_pix'))} px, {_fmt_num(ie.get('psize_A'), ' A/px')}) |"
        )
    for reex in pf.get("reextracted") or []:
        lines.append(
            f"| Re-extracted ({reex['job']}) | {_fmt_num(reex.get('particles'))} "
            f"(box {_fmt_num(reex.get('box_size_pix'))} px, {_fmt_num(reex.get('psize_A'), ' A/px')}) |"
        )

    final_maps = ps.get("final_maps") or []
    if final_maps:
        lines.append("")
        lines.append("### Final Maps & Validation Metrics")
        lines.append("| Job | Type | Particles | Sym | Box / psize | NoMask | Loose | AutoTight | Corrected | FSC 0.5 (corr) | B-factor | cFAR | Local Res (med [p25–p75]) |")
        lines.append("| :--- | :--- | ---: | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
        for fm in final_maps:
            f143 = fm.get("fsc_0143") or {}
            f05 = fm.get("fsc_05") or {}
            lr = fm.get("local_resolution") or {}
            od = fm.get("orientation_diagnostics") or {}
            cfar_val = fm.get("cfar") if fm.get("cfar") is not None else od.get("cfar")
            lr_s = (
                f"{lr['median_A']:.2f}A [{lr['p25_A']:.2f}–{lr['p75_A']:.2f}] ({lr.get('job', '')})"
                if lr.get("median_A") is not None
                else "-"
            )
            box_ps = f"{fm.get('box_size_pix') or '-'} / {_fmt_num(fm.get('pixel_size_A'), 'A')}"
            lines.append(
                f"| {fm['job']} | `{fm['type']}` | {_fmt_num(fm.get('particles'))} | {fm.get('symmetry') or '-'} "
                f"| {box_ps} | {_fmt_num(f143.get('no_mask'), 'A')} | {_fmt_num(f143.get('loose'), 'A')} "
                f"| {_fmt_num(f143.get('tight'), 'A')} | {_fmt_num(f143.get('corrected') or f143.get('final'), 'A')} "
                f"| {_fmt_num(f05.get('corrected') or f05.get('tight'), 'A')} "
                f"| {_fmt_num(fm.get('guinier_bfactor_A2'), ' A^2')} | {_fmt_num(cfar_val)} | {lr_s} |"
            )

    # DAG & job details
    lines.append("")
    lines.append("## Processing DAG & Job Details")
    for j in data["jobs"]:
        ws_s = ",".join(j["workspace_uids"]) or "-"
        role_tag = f"[{j['role']}]"
        dur_s = format_duration(j.get("duration_s"))
        fin_tag = " [FINAL]" if j.get("is_final_result") else ""
        title_s = f" — {j['title']}" if j.get("title") else ""
        lines.append("")
        lines.append(f"### {j['uid']} {role_tag}{fin_tag} `{j['type']}` ({ws_s}, {j['status']}, {dur_s}){title_s}")
        if j.get("description"):
            lines.append(f"> {j['description']}")
        if j.get("inputs"):
            inp_parts = []
            for slot, conns in j["inputs"].items():
                cs_list = []
                for c in conns:
                    ov = ""
                    if c.get("slot_overrides"):
                        ov = "{" + ",".join(f"{a}<-{b}" for a, b in c["slot_overrides"]) + "}"
                    cs_list.append(f"{c['job']}:{c['output']}{ov}")
                inp_parts.append(f"`{slot}`={', '.join(cs_list)}")
            lines.append(f"- **Inputs**: {'; '.join(inp_parts)}")
        if j.get("outputs"):
            out_s = ", ".join(f"`{k}`={v:,}" for k, v in j["outputs"].items())
            lines.append(f"- **Outputs**: {out_s}")
        if j.get("key_params"):
            kp_s = ", ".join(f"`{k}={v}`" for k, v in j["key_params"].items())
            lines.append(f"- **Key params**: {kp_s}")
        if j.get("non_default_params"):
            nd_s = ", ".join(f"`{k}={v}`" for k, v in j["non_default_params"].items())
            lines.append(f"- **Non-default params**: {nd_s}")
        if j.get("metrics"):
            m = j["metrics"]
            parts: list[str] = []
            for mk, mv in m.items():
                if mk == "classes" and isinstance(mv, list):
                    cls_s = ", ".join(
                        f"c{c['class']}:{c['particles']:,} ({c.get('pct','-')}%"
                        + (f", {c['fsc_final_A']}A" if c.get("fsc_final_A") else "")
                        + ")"
                        for c in mv
                    )
                    parts.append(f"classes=[{cls_s}]")
                elif mk == "field_stats":
                    continue
                else:
                    parts.append(f"{mk}={mv}")
            if parts:
                lines.append(f"- **Metrics**: {'; '.join(parts)}")

    if data.get("figures"):
        lines.append("")
        lines.append("## Exported Figure Assets")
        lines.append("| Job | Type | Plot | Format | Path / Status |")
        lines.append("| :--- | :--- | :--- | :--- | :--- |")
        for fg in data["figures"]:
            loc = fg.get("path") or f"ERROR: {fg.get('error', 'unknown')}"
            lines.append(f"| {fg['job']} | `{fg['type']}` | `{fg['plot']}` | `{fg['format']}` | `{loc}` |")

    lines.append("")
    return "\n".join(lines)
