from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from csctl.cli import main as cli_main
from csctl.config import CsctlConfig, InstanceConfig
from csctl.export import (
    _diff_params,
    _hist_quantiles,
    _param_equal,
    _redact_path_str,
    export_project,
    format_export_markdown,
)


def _out(
    otype: str,
    num_items: int | None = None,
    summary: dict[str, Any] | None = None,
    lss: dict[str, Any] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        type=otype,
        num_items=num_items,
        summary=summary or {},
        latest_summary_stats=lss or {},
    )


def _conn(job_uid: str, output: str, results: list[tuple[str, str]] | None = None) -> SimpleNamespace:
    res_objs = [SimpleNamespace(name=n, result=r) for n, r in (results or [])]
    return SimpleNamespace(job_uid=job_uid, output=output, results=res_objs)


def _make_job(
    uid: str,
    jtype: str,
    *,
    status: str = "completed",
    title: str = "",
    description: str = "",
    workspace_uids: list[str] | None = None,
    parents: list[str] | None = None,
    children: list[str] | None = None,
    inputs: dict[str, list[SimpleNamespace]] | None = None,
    outputs: dict[str, SimpleNamespace] | None = None,
    params: dict[str, Any] | None = None,
    is_final_result: bool = False,
    version: str = "v5.1.2",
    duration_s: int = 120,
) -> SimpleNamespace:
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    inp_root = {k: SimpleNamespace(connections=v) for k, v in (inputs or {}).items()}
    p_dict = dict(params or {})
    model = SimpleNamespace(
        title=title,
        description=description,
        workspace_uids=workspace_uids or ["W1"],
        parents=parents or [],
        children=children or [],
        is_final_result=is_final_result,
        version=version,
        version_created=version,
        started_at=t0,
        completed_at=t0 + timedelta(seconds=duration_s),
        spec=SimpleNamespace(
            inputs=SimpleNamespace(root=inp_root),
            outputs=SimpleNamespace(root=outputs or {}),
            params=SimpleNamespace(model_dump=lambda: dict(p_dict)),
        ),
    )
    return SimpleNamespace(uid=uid, type=jtype, status=status, model=model)


def _make_fsc_info() -> dict[str, Any]:
    return {
        "N": 256,
        "psize": 0.85,
        "radwn_nomask_A": 3.60,
        "radwn_sphericalmask_A": 3.40,
        "radwn_loosemask_A": 3.20,
        "radwn_resmask_A": 2.95,
        "radwn_autotight_A": 2.85,
        "radwn_autotight_noisesub_A": 2.90,
        "radwn_final_A": 2.90,
        "radwn_nomask_05_A": 5.80,
        "radwn_autotight_05_A": 3.30,
        "radwn_autotight_noisesub_05_A": 3.40,
    }


SAMPLE_FSC_TXT = """  wave_number\tfrequency\tfsc_nomask\tfsc_sphericalmask\tfsc_loosemask\tfsc_resmask\tfsc_autotight\tfsc_autotight_noisesub\tfsc_autotight_noisesub_raw
  0.5\t0.100\t1.000\t1.000\t1.000\t1.000\t1.000\t1.000\t1.000
  1.5\t0.250\t0.400\t0.500\t0.600\t0.700\t0.800\t0.750\t0.000
  2.5\t0.350\t0.100\t0.200\t0.250\t0.300\t0.400\t0.350\t0.000
  3.5\t0.450\t0.050\t0.080\t0.100\t0.110\t0.100\t0.050\t0.000
"""


def _build_synthetic_cs(
    *,
    nu_has_lss: bool = True,
    event_calls: list[str] | None = None,
    assets: dict[str, bytes] | None = None,
) -> SimpleNamespace:
    jobs = [
        _make_job(
            "J1",
            "import_movies",
            title="Import Movies",
            workspace_uids=["W1"],
            params={
                "blob_paths": "/mnt/storage/demo_dataset/grid1/*_fractions.tiff",
                "gainref_path": "/mnt/storage/demo_dataset/gain_ref.mrc",
                "psize_A": 0.85,
                "accel_kv": 300,
                "total_dose_e_per_A2": 50.0,
            },
            outputs={
                "imported_movies": _out(
                    "exposure",
                    1000,
                    summary={
                        "movie_blob/shape": [40, 4096, 5760],
                        "movie_blob/psize_A": 0.85,
                        "movie_blob/format": "TIFF",
                        "mscope_params/accel_kv": 300.0,
                        "mscope_params/cs_mm": 2.7,
                        "mscope_params/total_dose_e_per_A2": 50.0,
                        "mscope_params/phase_plate": False,
                    },
                )
            },
        ),
        _make_job(
            "J2",
            "patch_motion_correction_multi",
            parents=["J1"],
            inputs={"movies": [_conn("J1", "imported_movies")]},
            outputs={
                "micrographs": _out(
                    "exposure",
                    1000,
                    summary={
                        "micrograph_blob/shape": [4096, 5760],
                        "micrograph_blob/psize_A": 0.85,
                        "rigid_motion/frame_start": 0,
                        "rigid_motion/frame_end": 40,
                    },
                    lss={"motion_total_pix_mean": 18.42},
                )
            },
        ),
        _make_job(
            "J3",
            "patch_ctf_estimation_multi",
            parents=["J2"],
            inputs={"exposures": [_conn("J2", "micrographs")]},
            outputs={
                "exposures": _out(
                    "exposure",
                    1000,
                    summary={"ctf/amp_contrast": 0.1},
                    lss={
                        "df_avg_A_hist": [0, 10, 80, 10, 0],
                        "df_avg_A_hist_bin_edges": [4000.0, 8000.0, 12000.0, 18000.0, 22000.0, 30000.0],
                        "ctf_fit_to_A_hist": [20, 60, 20],
                        "ctf_fit_to_A_hist_bin_edges": [2.0, 3.0, 4.0, 5.0],
                        "df_ast_A_hist": [50, 50],
                        "df_ast_A_hist_bin_edges": [0.0, 200.0, 500.0],
                        "ice_thickness_rel_hist": [30, 70],
                        "ice_thickness_rel_hist_bin_edges": [0.9, 1.0, 1.2],
                    },
                )
            },
        ),
        _make_job(
            "J4",
            "curate_exposures_v2",
            parents=["J3"],
            inputs={"exposures": [_conn("J3", "exposures")]},
            outputs={
                "exposures_accepted": _out(
                    "exposure",
                    920,
                    lss={
                        "threshold_stats": {"ctf_fit_to_A": [0, 4.0], "astigmatism": [0, 600]},
                        "field_stats_all_exposures": [
                            {
                                "name": "defocus_avg",
                                "min": 7500.0,
                                "percentile_0_5": 8200.0,
                                "median": 14500.0,
                                "percentile_99_5": 21000.0,
                                "max": 23000.0,
                            },
                            {
                                "name": "ctf_fit_to_A",
                                "min": 2.1,
                                "percentile_0_5": 2.2,
                                "median": 3.0,
                                "percentile_99_5": 3.9,
                                "max": 6.5,
                            },
                        ],
                    },
                ),
                "exposures_rejected": _out("exposure", 80),
            },
        ),
        _make_job(
            "J5",
            "junk_detector_v1",
            parents=["J4"],
            inputs={"exposures": [_conn("J4", "exposures_accepted")]},
            outputs={
                "exposures": _out(
                    "exposure",
                    920,
                    lss={
                        "micrographs_with_junk": 120,
                        "micrographs_with_no_junk": 800,
                        "junk_area_fraction": 0.0421,
                        "total_particles_rejected": 0,
                    },
                )
            },
        ),
        _make_job(
            "J6",
            "blob_picker_gpu",
            parents=["J5"],
            inputs={"micrographs": [_conn("J5", "exposures")]},
            outputs={"particles": _out("particle", 250000)},
        ),
        _make_job(
            "J7",
            "inspect_picks_v2",
            parents=["J6"],
            inputs={"micrographs": [_conn("J5", "exposures")], "particles": [_conn("J6", "particles")]},
            outputs={"particles": _out("particle", 210000)},
        ),
        _make_job(
            "J8",
            "extract_micrographs_cpu_parallel",
            parents=["J7"],
            inputs={"micrographs": [_conn("J7", "micrographs")], "particles": [_conn("J7", "particles")]},
            params={"box_size_pix": 96},
            outputs={
                "particles": _out(
                    "particle",
                    205000,
                    summary={
                        "blob/shape": [96, 96],
                        "blob/psize_A": 2.55,
                        "location/micrograph_psize_A": 0.85,
                    },
                    lss={"junk_particles_rejected": 5000},
                ),
                "particles_rejected": _out("particle", 5000),
            },
        ),
        _make_job(
            "J9",
            "class_2D_new",
            parents=["J8"],
            inputs={"particles": [_conn("J8", "particles")]},
            params={"class2D_K": 100},
            outputs={
                "class_averages": _out("template", 100),
                "particles": _out("particle", 205000, lss={"mean_class_ESS": 42.5}),
            },
        ),
        _make_job(
            "J10",
            "select_2D",
            parents=["J9"],
            inputs={"templates": [_conn("J9", "class_averages")], "particles": [_conn("J9", "particles")]},
            outputs={
                "templates_selected": _out("template", 45),
                "templates_excluded": _out("template", 55),
                "particles_selected": _out("particle", 120000),
                "particles_excluded": _out("particle", 85000),
            },
        ),
        _make_job(
            "J11",
            "homo_abinit",
            parents=["J10"],
            inputs={"particles": [_conn("J10", "particles_selected")]},
            params={"abinit_K": 2, "abinit_symmetry": "C1"},
            outputs={
                "particles_class_0": _out("particle", 80000),
                "particles_class_1": _out("particle", 40000),
                "volume_class_0": _out("volume", 1, summary={"map/shape": [96, 96, 96], "map/psize_A": 2.55}, lss={"num_iters": 1200}),
                "volume_class_1": _out("volume", 1, summary={"map/shape": [96, 96, 96], "map/psize_A": 2.55}),
            },
        ),
        _make_job(
            "J12",
            "hetero_refine",
            parents=["J11"],
            inputs={"particles": [_conn("J10", "particles_selected")], "volume": [_conn("J11", "volume_class_0"), _conn("J11", "volume_class_1")]},
            outputs={
                "particles_class_0": _out("particle", 75000),
                "particles_class_1": _out("particle", 45000),
                "volume_class_0": _out(
                    "volume",
                    1,
                    summary={"map/shape": [96, 96, 96], "map/psize_A": 2.55},
                    lss={"radwn_final_A": 5.2, "radwn_nomask_A": 6.1, "radwn_resmask_A": 5.4},
                ),
                "volume_class_1": _out(
                    "volume",
                    1,
                    summary={"map/shape": [96, 96, 96], "map/psize_A": 2.55},
                    lss={"radwn_final_A": 7.8, "radwn_nomask_A": 9.1, "radwn_resmask_A": 8.0},
                ),
            },
        ),
        _make_job(
            "J13",
            "reference_motion_correction",
            parents=["J12"],
            inputs={"micrograph": [_conn("J5", "exposures")], "particles_0": [_conn("J12", "particles_class_0")]},
            params={"max_processing_stage": 3},
            outputs={
                "hyperparameters": _out("hyperparameter", 1),
                "particles_0": _out("particle", 74500),
                "particles_rejected_0": _out("particle", 500),
            },
        ),
        _make_job(
            "J14",
            "nonuniform_refine_new",
            title="Final Consensus NU",
            description="Primary consensus map",
            workspace_uids=["W2"],
            is_final_result=True,
            parents=["J13"],
            inputs={
                "particles": [_conn("J13", "particles_0")],
                "volume": [_conn("J12", "volume_class_0", [("mask", "mask_fsc_auto")])],
            },
            params={
                "refine_res_init": 15.0,
                "refine_symmetry": "C2",
                "do_dynamic_mask": False,
                "random_seed": 123456,
                "random_seed_default": 123456,
                "unused_default_zero": 0,
            },
            outputs={
                "particles": _out("particle", 74500),
                "volume": _out(
                    "volume",
                    1,
                    lss=(
                        {
                            "fsc_info_best": _make_fsc_info(),
                            "guinier_bfactor": -92.5,
                            "cfar": 0.6234,
                            "extent": 210.4,
                        }
                        if nu_has_lss
                        else {}
                    ),
                ),
            },
        ),
        _make_job(
            "J15",
            "nonuniform_refine_new",
            title="Sibling Alt NU",
            workspace_uids=["W2"],
            parents=["J13"],
            inputs={"particles": [_conn("J13", "particles_0")], "volume": [_conn("J12", "volume_class_0")]},
            params={"refine_res_init": 20.0, "refine_symmetry": "C1"},
            outputs={
                "particles": _out("particle", 74500),
                "volume": _out(
                    "volume",
                    1,
                    lss={"fsc_info_best": {**_make_fsc_info(), "radwn_final_A": 3.15}, "guinier_bfactor": -101.2},
                ),
            },
        ),
        _make_job(
            "J16",
            "local_resolution",
            workspace_uids=["W2"],
            parents=["J14"],
            inputs={"volume": [_conn("J14", "volume")]},
            params={"locres_fsc_thresh": 0.143},
            outputs={"volume": _out("volume", 1)},
        ),
        _make_job(
            "J17",
            "orientation_diagnostics",
            workspace_uids=["W2"],
            parents=["J14"],
            inputs={"volume": [_conn("J14", "volume")]},
            outputs={
                "volume_3DFSC": _out(
                    "volume",
                    1,
                    lss={
                        "cfar": 0.6512,
                        "tfar": 0.7123,
                        "scf_star": 0.8812,
                        "scf_pct_empty": 1.25,
                        "cfsc_worst_A": 3.45,
                        "cfsc_best_A": 2.72,
                        "cfsc_mean_A": 2.91,
                    },
                )
            },
        ),
        _make_job(
            "J18",
            "nonuniform_refine_new",
            status="failed",
            title="Failed Attempt",
            workspace_uids=["W2"],
            parents=["J13"],
            outputs={},
        ),
    ]

    events_map: dict[str, list[Any]] = {
        "J7": [
            SimpleNamespace(type="text", text="NCC score       >  0.250"),
            SimpleNamespace(type="text", text="Local power     >  20.500"),
            SimpleNamespace(type="text", text="Local power     <  115.000"),
        ],
        "J10": [
            SimpleNamespace(
                type="image",
                text="Selected 45 classes:",
                imgfiles=[
                    SimpleNamespace(fileid="f_sel2d_pdf", filetype="pdf"),
                    SimpleNamespace(fileid="f_sel2d_png", filetype="png"),
                ],
            ),
        ],
        "J13": [
            SimpleNamespace(
                type="text",
                text="Best hyperparameters: spatial prior 0.42, spatial corr dist 1500.0, accel prior 1.8",
            )
        ],
        "J14": [
            SimpleNamespace(type="text", text="B-factor of -92.5"),
            SimpleNamespace(type="text", text="cFAR: 0.6234"),
            SimpleNamespace(
                type="image",
                text="FSC Iteration 004",
                imgfiles=[SimpleNamespace(fileid="f_fsc_old", filetype="txt")],
            ),
            SimpleNamespace(
                type="image",
                text="FSC Iteration 005, after FSC-mask auto-tightening",
                imgfiles=[
                    SimpleNamespace(fileid="f_fsc_pdf", filetype="pdf"),
                    SimpleNamespace(fileid="f_fsc_png", filetype="png"),
                    SimpleNamespace(fileid="f_fsc_txt", filetype="txt"),
                ],
            ),
            SimpleNamespace(
                type="image",
                text="Viewing Direction Distribution Iteration 005",
                imgfiles=[
                    SimpleNamespace(fileid="f_view_pdf", filetype="pdf"),
                    SimpleNamespace(fileid="f_view_bld", filetype="bld"),
                ],
            ),
        ],
        "J16": [
            SimpleNamespace(type="text", text="Local resolution stats (min, 25th percentile, median, 75th percentile, max):"),
            SimpleNamespace(type="text", text="(2.104, 2.612, 2.851, 3.195, 6.412)"),
            SimpleNamespace(
                type="image",
                text="Local resolution map at FSC = 0.143",
                imgfiles=[SimpleNamespace(fileid="f_lr_pdf", filetype="pdf")],
            ),
        ],
        "J17": [
            SimpleNamespace(
                type="image",
                text="3DFSC volume central slices (clipped at 2.6 A)",
                imgfiles=[SimpleNamespace(fileid="f_3dfsc_png", filetype="png")],
            ),
        ],
    }

    reg_specs = [
        {
            "type": "nonuniform_refine_new",
            "params": {
                "refine_res_init": {"default": 30},
                "refine_symmetry": {"default": "C1"},
                "do_dynamic_mask": {"default": True},
                "random_seed": {"default": None},
                "random_seed_default": {"default": None},
                "unused_default_zero": {"default": False},
            },
        },
        {
            "type": "import_movies",
            "params": {
                "psize_A": {"default": None},
                "accel_kv": {"default": 300.0},
            },
        },
    ]

    asset_store = assets or {
        "f_fsc_txt": SAMPLE_FSC_TXT.encode("utf-8"),
        "f_fsc_pdf": b"%PDF-fsc",
        "f_fsc_png": b"\x89PNG-fsc",
        "f_view_pdf": b"%PDF-view",
        "f_view_bld": b"bld-data",
        "f_sel2d_pdf": b"%PDF-2d",
        "f_sel2d_png": b"\x89PNG-2d",
        "f_lr_pdf": b"%PDF-lr",
        "f_3dfsc_png": b"\x89PNG-3dfsc",
    }

    def _get_events(_p: str, juid: str) -> list[Any]:
        if event_calls is not None:
            event_calls.append(juid)
        return events_map.get(juid, [])

    def _download_asset(fid: str, buf: Any) -> None:
        buf.write(asset_store[fid])

    fake_proj = SimpleNamespace(
        uid="P99",
        title="Synthetic Demo Project",
        dir="/mnt/storage/cryo_projects/P99",
        model=SimpleNamespace(
            description="Synthetic benchmark pipeline",
            project_dir="/mnt/storage/cryo_projects/P99",
            project_params_pdef={
                "output_f16": True,
                "exec_path": "/opt/tools/env/bin/helper_tool",
            },
        ),
        find_jobs=lambda: list(jobs),
        find_workspaces=lambda: [
            SimpleNamespace(uid="W1", title="Preprocessing", model=SimpleNamespace(description="Preproc ws", groups=[])),
            SimpleNamespace(uid="W2", title="Refinement", model=SimpleNamespace(description="Refine ws", groups=[{"title": "Final", "description": "", "jobs": ["J14"]}])),
        ],
    )

    return SimpleNamespace(
        find_project=lambda _p: fake_proj,
        download_asset=_download_asset,
        api=SimpleNamespace(
            jobs=SimpleNamespace(get_event_logs=_get_events),
            projects=SimpleNamespace(get_job_register=lambda _p: {"specs": reg_specs}),
        ),
    )


def test_param_equal_diff_and_redact_paths() -> None:
    assert _param_equal(False, 0) is False
    assert _param_equal(True, 1) is False
    assert _param_equal(False, 0, param_type="boolean") is True
    assert _param_equal(True, 1, param_type="boolean") is True
    assert _param_equal(False, 1, param_type="boolean") is False
    assert _param_equal(30.0, 30) is True
    assert _param_equal(15.0, 30) is False

    reg = {
        "params": {
            "refine_res_init": {"default": 30},
            "refine_symmetry": {"default": "C1"},
            "do_dynamic_mask": {"default": True},
            "random_seed": {"default": None},
            "random_seed_default": {"default": None},
            "flag_false": {"default": 0},
            "bool_default_one": {"type": "boolean", "default": 1},
            "bool_changed": {"type": "boolean", "default": 1},
            "blob_paths": {"default": ""},
        }
    }
    non_def, key_p = _diff_params(
        {
            "refine_res_init": 30.0,
            "refine_symmetry": "C1",
            "do_dynamic_mask": False,
            "random_seed": 999,
            "random_seed_default": 999,
            "flag_false": False,
            "bool_default_one": True,
            "bool_changed": False,
            "blob_paths": "/mnt/lab/data/run1/*_fractions.tiff",
            "none_val": None,
        },
        reg,
        redact_paths=True,
    )
    assert "refine_res_init" not in non_def
    assert "refine_symmetry" not in non_def
    assert "random_seed" not in non_def
    assert "random_seed_default" not in non_def
    assert "none_val" not in non_def
    assert "bool_default_one" not in non_def
    assert non_def["bool_changed"] is False
    assert non_def["do_dynamic_mask"] is False
    assert non_def["flag_false"] is False
    assert non_def["blob_paths"] == "<REDACTED_PATH>/*_fractions.tiff"
    assert key_p["refine_symmetry"] == "C1"
    assert key_p["do_dynamic_mask"] is False

    assert _redact_path_str("/mnt/lab/projects/P1", is_dir=True) == "<REDACTED_PATH>"
    assert _redact_path_str(r"C:\data\movies\gain.mrc") == "<REDACTED_PATH>/gain.mrc"


def test_hist_quantiles() -> None:
    q = _hist_quantiles([0, 2, 6, 2, 0], [0.0, 1.0, 2.0, 3.0, 4.0, 5.0])
    assert q is not None
    assert q["min"] == 1.0
    assert q["max"] == 4.0
    assert q["median"] == 2.5
    assert _hist_quantiles([], [0.0]) is None
    assert _hist_quantiles([0, 0], [0.0, 1.0, 2.0]) is None


def test_export_lineage_siblings_diagnostics_and_redact(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    event_calls: list[str] = []
    cs = _build_synthetic_cs(nu_has_lss=True, event_calls=event_calls)
    monkeypatch.setattr("csctl.export.connect_cryosparc", lambda *a, **kw: cs)
    cfg = CsctlConfig(instance=InstanceConfig(base_url="http://localhost:39000"))

    fig_dir = tmp_path / "figs"
    data = export_project(
        cfg,
        "p99",
        final_jobs=["j14"],
        include_siblings=True,
        redact_paths=True,
        figures_dir=fig_dir,
    )

    by_uid = {j["uid"]: j for j in data["jobs"]}
    # Spine + diagnostic descendants (J16, J17) + sibling (J15), excluding failed J18
    assert "J1" in by_uid and "J14" in by_uid
    assert "J15" in by_uid and by_uid["J15"]["in_main_lineage"] is False and by_uid["J15"]["role"] == "sibling"
    assert "J16" in by_uid and by_uid["J16"]["role"] == "diagnostic"
    assert "J17" in by_uid and by_uid["J17"]["role"] == "diagnostic"
    assert "J18" not in by_uid

    # Slot override captured on J14 volume input
    assert by_uid["J14"]["inputs"]["volume"][0]["slot_overrides"] == [["mask", "mask_fsc_auto"]]
    # Param diff keeps bool-vs-int diff and strips RNG seeds
    assert by_uid["J14"]["non_default_params"]["unused_default_zero"] == 0
    assert "random_seed" not in by_uid["J14"]["non_default_params"]
    assert by_uid["J14"]["key_params"]["refine_symmetry"] == "C2"

    # Path redaction
    assert data["project"]["dir"] == "<REDACTED_PATH>"
    assert data["project"]["project_params"]["exec_path"] == "<REDACTED_PATH>/helper_tool"
    assert by_uid["J1"]["non_default_params"]["blob_paths"] == "<REDACTED_PATH>/*_fractions.tiff"
    assert by_uid["J1"]["non_default_params"]["gainref_path"] == "<REDACTED_PATH>/gain_ref.mrc"

    # Event logs: J14 should NOT be fetched for FSC since latest_summary_stats was present
    # (J14 IS fetched later for --figures-dir; J7/J13/J16 are fetched for targeted parsing)
    assert "J7" in event_calls and by_uid["J7"]["metrics"]["ncc_min"] == 0.25
    assert "J13" in event_calls and by_uid["J13"]["metrics"]["fitted_hyperparams"]["h1"] == 0.42
    assert "J16" in event_calls and by_uid["J16"]["metrics"]["median_A"] == 2.851

    # Paper summary
    ps = data["paper_summary"]
    assert ps["acquisition"]["total_movies"] == 1000
    assert ps["acquisition"]["defocus_range_um"]["source_job"] == "J4"
    assert ps["acquisition"]["defocus_range_um"]["median"] == 1.45
    assert ps["acquisition"]["curation"]["kept_pct"] == 92.0
    assert len(ps["final_maps"]) == 1
    fm = ps["final_maps"][0]
    assert fm["job"] == "J14"
    assert fm["symmetry"] == "C2"
    assert fm["fsc_0143"]["tight"] == 2.85
    assert fm["fsc_0143"]["corrected"] == 2.9
    assert fm["fsc_05"]["corrected"] == 3.4
    assert fm["guinier_bfactor_A2"] == -92.5
    assert fm["local_resolution"]["median_A"] == 2.851
    assert fm["orientation_diagnostics"]["cfar"] == 0.6512

    # Figures downloaded
    assert (fig_dir / "J10" / "selected_2d_classes.pdf").exists()
    assert (fig_dir / "J14" / "fsc_autotight.txt").exists()
    assert not (fig_dir / "J14" / "fsc_raw.txt").exists()
    assert (fig_dir / "J14" / "viewing_direction.pdf").exists()
    assert (fig_dir / "J16" / "local_res_map.pdf").exists()
    assert (fig_dir / "J17" / "3dfsc_slices.png").exists()

    # Markdown formatting
    md = format_export_markdown(data)
    assert "# CryoSPARC Project Export: P99" in md
    assert "Paper Summary (CNS Table 1 & Methods Fact Sheet)" in md
    assert "2.85A" in md and "C2" in md
    assert "[sibling]" in md and "[diagnostic]" in md
    assert "Exported Figure Assets" in md


def test_export_fsc_fallback_and_no_logs_and_workspace_final_only(monkeypatch: pytest.MonkeyPatch) -> None:
    event_calls: list[str] = []
    cs = _build_synthetic_cs(nu_has_lss=False, event_calls=event_calls)
    monkeypatch.setattr("csctl.export.connect_cryosparc", lambda *a, **kw: cs)
    cfg = CsctlConfig(instance=InstanceConfig(base_url="http://localhost:39000"))

    # With logs enabled, NU without lss falls back to FSC .txt asset
    data = export_project(cfg, "P99", workspaces=["W2"], final_only=True)
    by_uid = {j["uid"]: j for j in data["jobs"]}
    # Cross-workspace ancestors retained in spine
    assert "J1" in by_uid and "J14" in by_uid
    assert "J15" not in by_uid
    assert "J14" in event_calls
    assert by_uid["J14"]["metrics"]["fsc_0143"]["tight"] > 0
    assert by_uid["J14"]["metrics"]["guinier_bfactor_A2"] == -92.5

    # With --no-logs and lss present, ZERO event log calls occur
    event_calls_2: list[str] = []
    cs2 = _build_synthetic_cs(nu_has_lss=True, event_calls=event_calls_2)
    monkeypatch.setattr("csctl.export.connect_cryosparc", lambda *a, **kw: cs2)
    data2 = export_project(cfg, "P99", final_only=True, include_logs=False)
    assert event_calls_2 == []
    assert data2["paper_summary"]["final_maps"][0]["fsc_0143"]["tight"] == 2.85


def test_export_cli_writes_json_and_md(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cs = _build_synthetic_cs(nu_has_lss=True)
    monkeypatch.setattr("csctl.export.connect_cryosparc", lambda *a, **kw: cs)
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[instance]\nbase_url = "http://localhost:39000"\n', encoding="utf-8")

    out_json = tmp_path / "out.json"
    rc = cli_main(["--config", str(cfg_file), "export", "P99", "--final", "J14", "--out", str(out_json)])
    assert rc == 0 and out_json.exists()
    parsed = json.loads(out_json.read_text(encoding="utf-8"))
    assert parsed["project"]["uid"] == "P99"
    assert parsed["paper_summary"]["final_maps"][0]["job"] == "J14"

    out_md = tmp_path / "out.md"
    rc2 = cli_main(["--config", str(cfg_file), "export", "P99", "--final", "J14", "--out", str(out_md)])
    assert rc2 == 0 and out_md.exists()
    assert "# CryoSPARC Project Export: P99" in out_md.read_text(encoding="utf-8")


def test_export_two_stage_bootstrap_and_full_dataset_funnel(monkeypatch: pytest.MonkeyPatch) -> None:
    jobs = [
        _make_job(
            "J1",
            "import_movies",
            outputs={
                "imported_movies": _out(
                    "exposure",
                    1000,
                    summary={"movie_blob/shape": [40, 4096, 5760], "movie_blob/psize_A": 0.85, "mscope_params/accel_kv": 300.0},
                )
            },
        ),
        _make_job(
            "J2",
            "patch_motion_correction_multi",
            parents=["J1"],
            inputs={"movies": [_conn("J1", "imported_movies")]},
            outputs={"micrographs": _out("exposure", 1000, summary={"micrograph_blob/psize_A": 0.85})},
        ),
        _make_job(
            "J3",
            "blob_picker_gpu",
            parents=["J2"],
            inputs={"micrographs": [_conn("J2", "micrographs")]},
            outputs={"particles": _out("particle", 150000), "micrographs": _out("exposure", 100)},
        ),
        _make_job(
            "J4",
            "extract_micrographs_cpu_parallel",
            parents=["J3"],
            inputs={"micrographs": [_conn("J3", "micrographs")], "particles": [_conn("J3", "particles")]},
            outputs={
                "particles": _out(
                    "particle",
                    120000,
                    summary={"blob/shape": [96, 96], "blob/psize_A": 2.55, "location/micrograph_psize_A": 0.85},
                ),
                "micrographs": _out("exposure", 100),
            },
        ),
        _make_job(
            "J5",
            "homo_abinit",
            parents=["J4"],
            inputs={"particles": [_conn("J4", "particles")]},
            outputs={"volume_class_0": _out("volume", 1), "particles_class_0": _out("particle", 50000)},
        ),
        _make_job(
            "J6",
            "create_templates",
            parents=["J5"],
            inputs={"volume": [_conn("J5", "volume_class_0")]},
            outputs={"templates": _out("template", 50)},
        ),
        _make_job(
            "J7",
            "template_picker_gpu",
            parents=["J2", "J6"],
            inputs={"micrographs": [_conn("J2", "micrographs")], "templates": [_conn("J6", "templates")]},
            outputs={"particles": _out("particle", 1250000), "micrographs": _out("exposure", 1000)},
        ),
        _make_job(
            "J8",
            "template_picker_gpu",
            parents=["J2", "J6"],
            inputs={"micrographs": [_conn("J2", "micrographs")], "templates": [_conn("J6", "templates")]},
            outputs={"particles": _out("particle", 9999999), "micrographs": _out("exposure", 1000)},
        ),
        _make_job(
            "J9",
            "extract_micrographs_cpu_parallel",
            parents=["J7"],
            inputs={"micrographs": [_conn("J7", "micrographs")], "particles": [_conn("J7", "particles")]},
            outputs={
                "particles": _out(
                    "particle",
                    1050000,
                    summary={"blob/shape": [96, 96], "blob/psize_A": 2.55, "location/micrograph_psize_A": 0.85},
                ),
                "micrographs": _out("exposure", 1000),
            },
        ),
        _make_job(
            "J10",
            "extract_micrographs_cpu_parallel",
            parents=["J9"],
            inputs={"micrographs": [_conn("J7", "micrographs")], "particles": [_conn("J9", "particles")]},
            outputs={
                "particles": _out(
                    "particle",
                    200000,
                    summary={"blob/shape": [336, 336], "blob/psize_A": 0.85, "location/micrograph_psize_A": 0.85},
                ),
                "micrographs": _out("exposure", 995),
            },
        ),
        _make_job(
            "J11",
            "nonuniform_refine_new",
            is_final_result=True,
            parents=["J10"],
            inputs={"particles": [_conn("J10", "particles")]},
            outputs={"particles": _out("particle", 60000), "volume": _out("volume", 1, lss={"fsc_info_best": _make_fsc_info()})},
        ),
    ]
    fake_proj = SimpleNamespace(
        uid="P88",
        title="Two Stage Test",
        dir="/mnt/storage/cryo_projects/P88",
        model=SimpleNamespace(description="", project_dir="/mnt/storage/cryo_projects/P88", project_params_pdef={}),
        find_jobs=lambda: list(jobs),
        find_workspaces=lambda: [SimpleNamespace(uid="W1", title="Main", model=SimpleNamespace(description="", groups=[]))],
    )
    fake_cs = SimpleNamespace(
        find_project=lambda _p: fake_proj,
        download_asset=lambda *a, **kw: None,
        api=SimpleNamespace(
            jobs=SimpleNamespace(get_event_logs=lambda *a, **kw: []),
            projects=SimpleNamespace(get_job_register=lambda _p: {"specs": []}),
        ),
    )
    monkeypatch.setattr("csctl.export.connect_cryosparc", lambda *a, **kw: fake_cs)
    cfg = CsctlConfig(instance=InstanceConfig(base_url="http://localhost:39000"))

    data = export_project(cfg, "P88", final_jobs=["J11"], include_siblings=True, include_logs=False)
    pf = data["paper_summary"]["particles_funnel"]

    assert pf["bootstrap_picked"] == [
        {"job": "J3", "type": "blob_picker_gpu", "count": 150000, "micrographs": 100}
    ]
    assert pf["bootstrap_extracted"] == [
        {"job": "J4", "particles": 120000, "box_size_pix": 96, "psize_A": 2.55, "micrographs": 100}
    ]
    # Main-lineage J7 chosen over sibling J8
    assert pf["initial_picked"] == {
        "job": "J7",
        "type": "template_picker_gpu",
        "count": 1250000,
        "micrographs": 1000,
    }
    assert pf["initial_extracted"] == {
        "job": "J9",
        "particles": 1050000,
        "box_size_pix": 96,
        "psize_A": 2.55,
        "micrographs": 1000,
    }
    assert pf["reextracted"] == [
        {"job": "J10", "particles": 200000, "box_size_pix": 336, "psize_A": 0.85, "micrographs": 995}
    ]

    md = format_export_markdown(data)
    assert "| Template/bootstrap picked (J3, `blob_picker_gpu`) | 150,000 (100 micrographs) |" in md
    assert "| Initial picked (J7, `template_picker_gpu`) | 1,250,000 (1,000 micrographs) |" in md
    assert "| Initial extracted (J9) | 1,050,000 (box 96 px, 2.55 A/px) |" in md
    assert "| Re-extracted (J10) | 200,000 (box 336 px, 0.85 A/px) |" in md
