from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from csctl.cli import _parse_float_list, build_parser
from csctl.config import CsctlConfig, InstanceConfig, LaneConfig
from csctl.interactive import (
    _build_inspect_render_script,
    _sample_even_indices,
    _stats_for_array,
    compute_threshold_estimates,
    derive_candidate_thresholds,
    inspect_summary,
)


def test_stats_for_array_base_and_extended() -> None:
    arr = np.linspace(0.0, 100.0, 1001)
    arr_with_nan = np.concatenate([arr, [np.nan, np.inf]])

    base = _stats_for_array(arr_with_nan)
    assert base["n"] == 1001
    assert base["nan"] == 2
    assert base["p50"] == 50.0
    assert "p10" not in base

    ext = _stats_for_array(arr_with_nan, extended=True)
    for key in ("p5", "p10", "p25", "p50", "p75", "p80", "p85", "p90", "p95", "p98", "p99", "p99.5"):
        assert key in ext
    assert ext["p10"] == 10.0
    assert ext["p25"] == 25.0
    assert ext["p75"] == 75.0
    assert ext["p80"] == 80.0
    assert ext["p85"] == 85.0
    assert ext["p90"] == 90.0
    assert ext["p98"] == 98.0

    empty = _stats_for_array(np.array([np.nan]), extended=True)
    assert empty == {"n": 0, "nan": 1}


def test_sample_even_indices_dedup_and_bounds() -> None:
    order = np.arange(100)
    idx_full = _sample_even_indices(order, 30, low=0.0, high=1.0)
    assert len(idx_full) == 30
    assert idx_full[0] == 0
    assert idx_full[-1] == 99
    assert idx_full == sorted(set(idx_full))

    idx_small = _sample_even_indices(np.arange(3), 10, low=0.0, high=1.0)
    assert idx_small == [0, 1, 2]

    idx_one = _sample_even_indices(order, 1, low=0.1, high=0.9)
    assert len(idx_one) == 1
    assert 40 <= idx_one[0] <= 60


def test_derive_candidate_thresholds_auto_and_overrides() -> None:
    rng = np.random.default_rng(42)
    # Moderate scale power distribution (~10..120)
    pwr = rng.lognormal(mean=3.2, sigma=0.5, size=5000)
    cands = derive_candidate_thresholds(pwr, ncc_min=0.35)
    assert len(cands) == 3
    pmins = [c[1] for c in cands]
    pmaxs = [c[2] for c in cands]
    assert all(c[0] == 0.35 for c in cands)
    assert len(set(pmins)) == 3
    assert pmins == sorted(pmins)
    assert len(set(pmaxs)) == 1
    assert pmaxs[0] > max(pmins)
    assert pmaxs[0] >= float(np.percentile(pwr, 99.5))

    # Small scale distribution (0..1)
    pwr_small = np.linspace(0.05, 0.95, 2000)
    cands_small = derive_candidate_thresholds(pwr_small, ncc_min=0.2)
    assert len(cands_small) == 3
    assert len({c[1] for c in cands_small}) == 3
    assert cands_small[0][2] > cands_small[-1][1]

    # Explicit overrides
    cands_override = derive_candidate_thresholds(
        pwr, ncc_min=0.4, power_mins=[15.0, 25.0, 35.0], power_max=150.0
    )
    assert cands_override == [
        (0.4, 15.0, 150.0),
        (0.4, 25.0, 150.0),
        (0.4, 35.0, 150.0),
    ]

    # Constant and empty edge cases
    cands_const = derive_candidate_thresholds(np.full(50, 10.0), ncc_min=0.3)
    assert len(cands_const) >= 1
    assert cands_const[0][2] > cands_const[0][1]

    cands_empty = derive_candidate_thresholds(np.array([]), ncc_min=0.3)
    assert len(cands_empty) == 1
    assert cands_empty[0][2] > cands_empty[0][1]


def test_compute_threshold_estimates_math_and_monotonicity() -> None:
    ncc = np.array([0.1, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 0.99])
    pwr = np.array([5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 35.0, 40.0, 45.0, 200.0])
    candidates = [
        (0.3, 10.0, 100.0),  # keeps indices 1..8 -> 8/10 = 80%
        (0.3, 25.0, 100.0),  # keeps indices 4..8 -> 5/10 = 50%
        (0.3, 40.0, 100.0),  # keeps indices 7..8 -> 2/10 = 20%
    ]
    est = compute_threshold_estimates(
        ncc, pwr, candidates, n_mics_sampled=2, n_mics_total=100
    )
    assert len(est) == 3
    assert est[0]["kept_in_sample"] == 8
    assert est[0]["total_in_sample"] == 10
    assert est[0]["kept_pct"] == 80.0
    assert est[0]["estimated_picks_per_mic"] == 4.0
    assert est[0]["estimated_total_picks"] == 400

    assert est[1]["kept_pct"] == 50.0
    assert est[1]["estimated_total_picks"] == 250

    assert est[2]["kept_pct"] == 20.0
    assert est[2]["estimated_total_picks"] == 100

    # Empty input returns 0 cleanly
    est_empty = compute_threshold_estimates(
        np.array([]), np.array([]), candidates, n_mics_sampled=0, n_mics_total=100
    )
    assert all(e["kept_pct"] == 0.0 and e["estimated_total_picks"] == 0 for e in est_empty)


def test_build_inspect_render_script_compiles_and_has_grid() -> None:
    script = _build_inspect_render_script("/tmp/in.json", "/tmp/out.jpg", "/tmp/grid.jpg")
    compile(script, "<remote_inspect_render>", "exec")
    assert "max_width=1600" in script
    assert "max_width=1800" in script
    assert 'edgecolor="lime"' in script
    assert "grid_bytes" in script


def test_cli_inspect_summary_args_and_float_list() -> None:
    parser = build_parser()

    args_default = parser.parse_args(["inspect", "summary", "P1", "J10"])
    assert args_default.project == "P1"
    assert args_default.job == "J10"
    assert args_default.n_mics == 4
    assert args_default.stats_mics == 30
    assert args_default.ncc_min == 0.3
    assert args_default.power_mins is None
    assert args_default.power_max is None

    args_custom = parser.parse_args(
        [
            "inspect",
            "summary",
            "P2",
            "J20",
            "--n-mics",
            "5",
            "--stats-mics",
            "20",
            "--ncc-min",
            "0.25",
            "--power-mins",
            "15, 25, 35",
            "--power-max",
            "180",
        ]
    )
    assert args_custom.n_mics == 5
    assert args_custom.stats_mics == 20
    assert args_custom.ncc_min == 0.25
    assert _parse_float_list(args_custom.power_mins) == [15.0, 25.0, 35.0]
    assert args_custom.power_max == 180.0
    assert _parse_float_list(None) is None
    assert _parse_float_list("  ") is None
    with pytest.raises(ValueError):
        _parse_float_list("10,not_a_number")


def test_inspect_summary_mocked_flow(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    n_total = 50
    rng = np.random.default_rng(123)
    df_vals = np.linspace(5000.0, 25000.0, n_total)
    mics_ds = {
        "uid": [f"mic_{i:03d}" for i in range(n_total)],
        "ctf/df1_A": df_vals,
        "ctf/df2_A": df_vals + 200.0,
        "micrograph_blob_denoised/path": [f"J2/mics/mic_{i:03d}.mrc" for i in range(n_total)],
    }

    get_picks_calls: list[str] = []

    class FakeJob:
        status = "waiting"

        def __init__(self) -> None:
            conn = SimpleNamespace(job_uid="J2", output="micrographs")
            self.model = SimpleNamespace(
                spec=SimpleNamespace(
                    inputs=SimpleNamespace(root={"micrographs": SimpleNamespace(connections=[conn])})
                )
            )

        def interact(self, action: str, params: dict, timeout: int = 30):
            assert action == "get_picks"
            uid = params["mic_uid"]
            get_picks_calls.append(uid)
            # 20 synthetic picks per micrograph: [x, y, ncc, power]
            xs = rng.uniform(0.1, 0.9, size=20)
            ys = rng.uniform(0.1, 0.9, size=20)
            ncc = rng.uniform(0.2, 0.9, size=20)
            pwr = rng.uniform(5.0, 80.0, size=20)
            return np.column_stack([xs, ys, ncc, pwr]).tolist()

    class FakeMicsJob:
        def load_output(self, output: str):
            assert output == "micrographs"
            return mics_ds

    class FakeProject:
        dir = "/srv/cryosparc/P1"

        def find_job(self, uid: str):
            return FakeJob() if uid == "J10" else FakeMicsJob()

    class FakeCS:
        def find_project(self, uid: str):
            assert uid == "P1"
            return FakeProject()

    monkeypatch.setattr("csctl.interactive.connect_cryosparc", lambda inst, timeout=60: FakeCS())

    lane = LaneConfig(name="lane1", ssh_host="worker.example", remote_python="/opt/py/bin/python")
    monkeypatch.setattr("csctl.interactive.pick_ssh_lane", lambda lanes, data_path=None, preferred=None: lane)
    monkeypatch.setattr("csctl.interactive.resolve_remote_python", lambda l: l.remote_python)

    uploaded_payload: dict = {}
    ssh_cmds: list[str] = []

    def fake_ssh_run(host: str, cmd: str, timeout: int = 30, stdin_text: str | None = None):
        ssh_cmds.append(cmd)
        if cmd.startswith("cat > "):
            assert stdin_text is not None
            uploaded_payload.update(json.loads(stdin_text))
        return SimpleNamespace(returncode=0, stdout='{"montage_bytes": 1024, "grid_bytes": 2048}', stderr="")

    scp_calls: list[tuple[str, str]] = []

    def fake_scp_from(host: str, remote_path: str, local_path: str, timeout: int = 60):
        scp_calls.append((remote_path, local_path))
        Path(local_path).write_bytes(b"JPEG" * 512)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("csctl.interactive.ssh_run", fake_ssh_run)
    monkeypatch.setattr("csctl.interactive.scp_from", fake_scp_from)

    cfg = CsctlConfig(instance=InstanceConfig(base_url="http://localhost:39000"), lanes=[lane])
    res = inspect_summary(
        cfg,
        "p1",
        "j10",
        out_dir=str(tmp_path),
        n_mics=4,
        stats_mics=20,
        ncc_min=0.3,
    )

    # No duplicate get_picks calls for overlapping micrographs
    assert len(get_picks_calls) == len(set(get_picks_calls))
    assert 20 <= len(get_picks_calls) <= 24

    # Backward-compatible keys
    assert res["project"] == "P1"
    assert res["job"] == "J10"
    assert res["n_micrographs_sampled"] == 4
    assert res["ncc_stats_sample"]["n"] == 80
    assert res["power_stats_sample"]["n"] == 80
    assert Path(res["montage_jpg"]).name == "P1_J10_inspect.jpg"
    assert res["montage_kb"] == 2.0

    # New global stats & threshold grid keys
    assert res["n_micrographs_total"] == 50
    assert res["n_micrographs_stats_sampled"] == 20
    assert res["ncc_stats_global"]["n"] == 400
    assert res["power_stats_global"]["n"] == 400
    for pct_key in ("p10", "p25", "p75", "p80", "p85", "p90", "p98"):
        assert pct_key in res["ncc_stats_global"]
        assert pct_key in res["power_stats_global"]
    assert len(res["candidate_thresholds"]) == 3
    assert len(res["threshold_estimates"]) == 3
    assert Path(res["threshold_grid_jpg"]).name == "P1_J10_threshold_grid.jpg"
    assert res["threshold_grid_kb"] == 2.0

    # Payload & cleanup verification
    assert len(uploaded_payload["mics"]) == 4
    assert len(uploaded_payload["candidates"]) == 3
    assert len(scp_calls) == 2
    assert any(cmd.startswith("rm -f ") and "_grid.jpg" in cmd for cmd in ssh_cmds)
