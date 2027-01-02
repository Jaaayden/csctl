import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from csctl.config import CsctlConfig, LaneConfig, MicroscopePreset, NotifyConfig, WatchConfig
from csctl.state import ProjectStateStore
from csctl.watch import (
    CopySnapshot,
    _net_retry_delay,
    evaluate_copy_state,
    parse_progress_from_logs,
    run_watch,
    run_watch_copy,
)


def test_parse_progress_from_logs() -> None:
    d, t, s = parse_progress_from_logs(["Started job", "Processed 120 of 500 movies"])
    assert (d, t) == (120, 500)
    d2, t2, _ = parse_progress_from_logs(["Done iteration 12"])
    assert d2 == 12 and t2 is None


def test_evaluate_copy_state_nfs_skew_immune() -> None:
    # Old NFS mtime must NOT trigger stall if count just changed (unchanged_sec=30)
    old_mtime = 1000.0
    assert evaluate_copy_state(
        CopySnapshot(count=100, total_bytes=10, max_mtime=old_mtime, open_writers=0),
        expected=500, unchanged_sec=30,
    ) == "in_progress"
    # Open writer blocks completion even at expected count
    assert evaluate_copy_state(
        CopySnapshot(count=500, total_bytes=10, max_mtime=old_mtime, open_writers=1),
        expected=500, unchanged_sec=120,
    ) == "in_progress"
    # Exact count stable >= 60s completes
    assert evaluate_copy_state(
        CopySnapshot(count=500, total_bytes=10, max_mtime=old_mtime, open_writers=0),
        expected=500, unchanged_sec=60,
    ) == "completed_exact"
    # Near count (96%) stable 90s still waiting; 120s completes
    assert evaluate_copy_state(
        CopySnapshot(count=480, total_bytes=10, max_mtime=old_mtime, open_writers=0),
        expected=500, unchanged_sec=90,
    ) == "in_progress"
    assert evaluate_copy_state(
        CopySnapshot(count=480, total_bytes=10, max_mtime=old_mtime, open_writers=0),
        expected=500, unchanged_sec=120,
    ) == "completed_near"
    # Far below expected unchanged >= 10 min stalls
    assert evaluate_copy_state(
        CopySnapshot(count=100, total_bytes=10, max_mtime=old_mtime, open_writers=0),
        expected=500, unchanged_sec=600,
    ) == "stalled"


class _FakeJob:
    def __init__(self, uid: str, jtype: str, statuses: list[str], counts: list[int]):
        self.uid = uid
        self.type = jtype
        self._statuses = statuses
        self._counts = counts
        self._idx = 0
        self.status = statuses[0]
        self.model = SimpleNamespace(
            title="",
            queued_to_lane="n1",
            started_at=datetime.now(timezone.utc),
            completed_at=None,
            completed_count=counts[0],
            progress=[],
            errors_run=[],
            build_errors=[],
            spec=SimpleNamespace(outputs=SimpleNamespace(root={})),
        )

    def refresh(self) -> None:
        i = min(self._idx, len(self._statuses) - 1)
        self.status = self._statuses[i]
        self.model.completed_count = self._counts[i]
        self._idx += 1


def _fake_cs(job: _FakeJob):
    proj = SimpleNamespace(find_job=lambda _u: job)
    return SimpleNamespace(
        find_project=lambda _p: proj,
        api=SimpleNamespace(jobs=SimpleNamespace(get_event_logs=lambda *a, **kw: [])),
    )


def test_watch_stall_detection_vs_progress(monkeypatch, tmp_path: Path, capsys) -> None:
    monkeypatch.setenv("CSCTL_STATE_DIR", str(tmp_path))
    monkeypatch.setattr("csctl.watch.time.sleep", lambda _s: None)
    clock = [0.0]

    def fake_mono() -> float:
        clock[0] += 1200.0  # +20 min per tick
        return clock[0]

    monkeypatch.setattr("csctl.watch.time.monotonic", fake_mono)
    cfg = CsctlConfig(
        notify=NotifyConfig(provider="none"),
        watch=WatchConfig(poll_interval_sec=5, stall_minutes=60),
    )

    # Case 1: progressing every poll -> NEVER stalls, completes cleanly with code 0
    j_prog = _FakeJob("J1", "patch_motion", ["running"] * 10 + ["completed"], list(range(11)))
    monkeypatch.setattr("csctl.watch.connect_cryosparc", lambda *a, **kw: _fake_cs(j_prog))
    rc = run_watch(cfg, "P1", ["J1"], no_awake=True, bark_done=False)
    assert rc == 0
    out_line = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(out_line)["reason"] == "all_completed"

    # Case 2: frozen progress -> triggers stall exit code 3 WITHOUT sending Bark
    sent = []
    monkeypatch.setattr("csctl.watch.send_notification", lambda *a, **kw: sent.append(a) or (True, "ok"))
    clock[0] = 0.0
    j_stall = _FakeJob("J2", "patch_motion", ["running"] * 20, [5] * 20)
    monkeypatch.setattr("csctl.watch.connect_cryosparc", lambda *a, **kw: _fake_cs(j_stall))
    rc2 = run_watch(cfg, "P1", ["J2"], no_awake=True)
    assert rc2 == 3
    assert sent == []  # Agent self-heal first!
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["reason"] == "stalled"


def test_watch_failure_wakes_agent_without_default_bark(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CSCTL_STATE_DIR", str(tmp_path))
    sent = []
    monkeypatch.setattr("csctl.watch.send_notification", lambda *a, **kw: sent.append(a) or (True, "ok"))
    j_fail = _FakeJob("J3", "homo_abinit", ["failed"], [0])
    monkeypatch.setattr("csctl.watch.connect_cryosparc", lambda *a, **kw: _fake_cs(j_fail))
    cfg = CsctlConfig(notify=NotifyConfig(provider="bark", bark_url="https://api.day.app/k/"))
    rc = run_watch(cfg, "P1", ["J3"], no_awake=True)
    assert rc == 2
    assert sent == []


def test_state_store_idempotent_notifications(tmp_path: Path) -> None:
    s1 = ProjectStateStore("P1", state_dir=tmp_path)
    assert not s1.is_notified("J1", "completed")
    s1.mark_notified("J1", "completed", "import_movies")
    s1.save()
    s2 = ProjectStateStore("P1", state_dir=tmp_path)
    assert s2.is_notified("J1", "completed")


def test_net_retry_delay_backoff() -> None:
    # Bounded mode keeps <= 30s
    assert _net_retry_delay(1, 60, unlimited=False) == 30.0
    assert _net_retry_delay(4, 20, unlimited=False) == 20.0
    # Unlimited mode backs off 15 -> 30 -> 60 (capped at max(interval, 60))
    assert _net_retry_delay(1, 60, unlimited=True) == 15.0
    assert _net_retry_delay(2, 60, unlimited=True) == 30.0
    assert _net_retry_delay(3, 60, unlimited=True) == 60.0
    assert _net_retry_delay(10, 60, unlimited=True) == 60.0
    assert _net_retry_delay(5, 90, unlimited=True) == 90.0


def test_watch_unlimited_net_retry_recovers_without_false_stall(monkeypatch, tmp_path: Path, capsys) -> None:
    monkeypatch.setenv("CSCTL_STATE_DIR", str(tmp_path))
    clock = [0.0]

    def fake_mono() -> float:
        return clock[0]

    def fake_sleep(sec: float) -> None:
        clock[0] += sec

    monkeypatch.setattr("csctl.watch.time.monotonic", fake_mono)
    monkeypatch.setattr("csctl.watch.time.sleep", fake_sleep)

    # First poll: running at count 10; next 25 polls (~25 min outage) raise ConnectionError;
    # then reconnects with same count 10 (must NOT false-stall despite outage > stall_minutes=20!),
    # then completes cleanly.
    j = _FakeJob("J10", "homo_abinit", ["running", "running", "completed"], [10, 10, 100])
    calls = [0]

    def flaky_connect(*_a, **_kw):
        calls[0] += 1
        if 2 <= calls[0] <= 26:
            raise ConnectionError("network unreachable")
        return _fake_cs(j)

    monkeypatch.setattr("csctl.watch.connect_cryosparc", flaky_connect)
    cfg = CsctlConfig(
        notify=NotifyConfig(provider="none"),
        watch=WatchConfig(poll_interval_sec=60, stall_minutes=20, max_net_errors=0),
    )
    rc = run_watch(cfg, "P1", ["J10"], no_awake=True, bark_done=False)
    assert rc == 0
    out = capsys.readouterr().out
    assert "reconnected after 25 errors" in out
    assert json.loads(out.strip().splitlines()[-1])["reason"] == "all_completed"


def test_watch_unlimited_net_retry_respects_max_wait(monkeypatch, tmp_path: Path, capsys) -> None:
    monkeypatch.setenv("CSCTL_STATE_DIR", str(tmp_path))
    clock = [0.0]
    monkeypatch.setattr("csctl.watch.time.monotonic", lambda: clock[0])

    def fake_sleep(sec: float) -> None:
        clock[0] += sec

    monkeypatch.setattr("csctl.watch.time.sleep", fake_sleep)
    monkeypatch.setattr(
        "csctl.watch.connect_cryosparc",
        lambda *_a, **_kw: (_ for _ in ()).throw(ConnectionError("offline")),
    )
    cfg = CsctlConfig(
        notify=NotifyConfig(provider="none"),
        watch=WatchConfig(poll_interval_sec=30, max_net_errors=0),
    )
    rc = run_watch(cfg, "P1", ["J11"], max_wait_sec=90, no_awake=True, bark_done=False)
    assert rc == 5
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["reason"] == "max_wait_reached"
    assert payload["consecutive_errors"] >= 3


def test_watch_copy_unlimited_net_retry_recovers(monkeypatch, capsys) -> None:
    clock = [0.0]
    monkeypatch.setattr("csctl.watch.time.monotonic", lambda: clock[0])

    def fake_sleep(sec: float) -> None:
        clock[0] += sec

    monkeypatch.setattr("csctl.watch.time.sleep", fake_sleep)
    calls = [0]

    def flaky_snap(*_a, **_kw) -> CopySnapshot:
        calls[0] += 1
        if calls[0] == 1:
            return CopySnapshot(count=100, total_bytes=1024, max_mtime=100.0, open_writers=0)
        if 2 <= calls[0] <= 15:
            raise RuntimeError("SSH disconnected")
        return CopySnapshot(count=500, total_bytes=5120, max_mtime=200.0, open_writers=0)

    monkeypatch.setattr("csctl.watch._remote_copy_snapshot", flaky_snap)
    cfg = CsctlConfig(
        lanes=[LaneConfig(name="n1", ssh_host="u@h")],
        microscopes={"default": MicroscopePreset(name="default")},
        notify=NotifyConfig(provider="none"),
        watch=WatchConfig(copy_stall_minutes=10, max_net_errors=0),
    )
    rc = run_watch_copy(
        cfg,
        "/data/movies",
        expected=500,
        poll_interval=30,
        stable_exact_sec=60,
        no_awake=True,
        bark_done=False,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "reconnected after 14 errors" in out
    assert json.loads(out.strip().splitlines()[-1])["reason"] == "completed_exact"


def test_serialize_run_error_in_watch_and_state(tmp_path, monkeypatch, capsys):
    import json
    from types import SimpleNamespace
    from csctl.watch import run_watch

    class FakeRunError:
        def __init__(self, message: str, warning: bool = False):
            self.message = message
            self.warning = warning

        def model_dump(self, mode: str = "json"):
            return {"message": self.message, "warning": self.warning}

    class FakePlainError:
        def __init__(self, message: str, warning: bool = False):
            self.message = message
            self.warning = warning

    from csctl.config import InstanceConfig
    cfg = CsctlConfig(instance=InstanceConfig(base_url="http://127.0.0.1:39000"))
    m_run = SimpleNamespace(
        title="RBMC",
        queued_to_lane="laneA",
        started_at=None,
        completed_at=None,
        completed_count=0,
        progress=None,
        output_result_groups=[],
        errors_run=[FakeRunError("Removed 10 edge particles", warning=True), FakePlainError("Minor warn", warning=True)],
        build_errors=[],
    )
    m_done = SimpleNamespace(**{**m_run.__dict__})
    jobs = [
        SimpleNamespace(uid="J1", type="reference_motion_correction", status="running", model=m_run, refresh=lambda: None),
        SimpleNamespace(uid="J1", type="reference_motion_correction", status="completed", model=m_done, refresh=lambda: None),
    ]
    calls = {"i": 0}

    def fake_connect(_cfg, timeout=None):
        def find_job(_j):
            idx = min(calls["i"], len(jobs) - 1)
            calls["i"] += 1
            return jobs[idx]

        return SimpleNamespace(
            find_project=lambda _p: SimpleNamespace(find_job=find_job),
            api=SimpleNamespace(jobs=SimpleNamespace(get_event_logs=lambda _p, _j: [])),
        )

    monkeypatch.setattr("csctl.state.default_state_dir", lambda: tmp_path)
    monkeypatch.setattr("csctl.watch.connect_cryosparc", fake_connect)
    monkeypatch.setattr("csctl.watch.time.sleep", lambda _s: None)
    status_md = tmp_path / "status.md"
    rc = run_watch(cfg, "P1", ["J1"], poll_interval=1, status_md_path=status_md, no_awake=True, bark_done=False)
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out.strip().splitlines()[-1])
    assert payload["reason"] == "all_completed"
    state_json = json.loads((tmp_path / "P1_state.json").read_text(encoding="utf-8"))
    errs = state_json["last_jobs"]["J1"]["errors_run"]
    assert errs == [
        {"message": "Removed 10 edge particles", "warning": True},
        {"message": "Minor warn", "warning": True},
    ]


def test_extract_job_progress_tracks_in_place_progress_bar():
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from csctl.watch import extract_job_progress

    t_old = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
    t_new = datetime(2026, 1, 1, 11, 5, 0, tzinfo=timezone.utc)
    # Progress bar sits at index 0 and is updated in-place; >20 later events follow.
    events = [
        SimpleNamespace(
            text="Movies processed:\n[▇▇▇---] 2515/5939 (42%)",
            created_at=t_old,
            updated_at=t_new,
        )
    ] + [
        SimpleNamespace(text=f"Example plot {i}", created_at=t_old, updated_at=t_old)
        for i in range(25)
    ]
    job = SimpleNamespace(
        uid="J94",
        type="reference_motion_correction",
        status="running",
        refresh=lambda: None,
        model=SimpleNamespace(
            title="RBMC",
            queued_to_lane="laneA",
            started_at=t_old,
            completed_at=None,
            completed_count=0,
            progress=None,
            output_result_groups=[],
            errors_run=[],
            build_errors=[],
        ),
    )
    cs = SimpleNamespace(api=SimpleNamespace(jobs=SimpleNamespace(get_event_logs=lambda _p, _j: events)))
    info = extract_job_progress(cs, "P1", job, fetch_tail=True)
    assert info["done"] == 2515
    assert info["total"] == 5939
    assert info["last_event_ts"] == t_new.isoformat()
    assert "2515/5939" in info["last_msg"]


def test_is_resource_queued_distinguishes_inputs_vs_resources() -> None:
    from csctl.watch import _is_resource_queued

    assert not _is_resource_queued(
        {"status": "queued", "queue_status": "waiting_inputs", "queue_message": "Waiting because inputs are not ready."}
    )
    assert not _is_resource_queued(
        {"status": "running", "queue_status": "waiting_resources", "queue_message": "Resources needed: GPUs: 4"}
    )
    assert _is_resource_queued(
        {"status": "queued", "queue_status": "waiting_resources", "queue_message": "Resources needed: GPUs: 6"}
    )
    assert _is_resource_queued(
        {"status": "queued", "queue_status": None, "queue_message": "Waiting for 4 GPUs on lane-a"}
    )


def test_watch_queued_resources_wakes_agent_without_bark(monkeypatch, tmp_path: Path, capsys) -> None:
    monkeypatch.setenv("CSCTL_STATE_DIR", str(tmp_path))
    clock = [0.0]

    def fake_mono() -> float:
        return clock[0]

    def fake_sleep(sec: float) -> None:
        clock[0] += sec

    monkeypatch.setattr("csctl.watch.time.monotonic", fake_mono)
    monkeypatch.setattr("csctl.watch.time.sleep", fake_sleep)
    sent = []
    monkeypatch.setattr("csctl.watch.send_notification", lambda *a, **kw: sent.append(a) or (True, "ok"))

    j1 = _FakeJob("J1", "patch_ctf_estimation_multi", ["queued"] * 12, [0] * 12)
    j1.model.queue_status = "waiting_resources"
    j1.model.queue_message = "Resources needed: GPUs: 6"
    j1.model.spec = SimpleNamespace(
        outputs=SimpleNamespace(root={}),
        params=SimpleNamespace(model_dump=lambda: {"compute_num_gpus": 6}),
    )
    j2 = _FakeJob("J2", "curate_exposures_v2", ["queued"] * 12, [0] * 12)
    j2.model.queue_status = "waiting_inputs"
    j2.model.queue_message = "Waiting because inputs are not ready."

    jobs = {"J1": j1, "J2": j2}
    proj = SimpleNamespace(find_job=lambda u: jobs[u])
    cs = SimpleNamespace(
        find_project=lambda _p: proj,
        api=SimpleNamespace(jobs=SimpleNamespace(get_event_logs=lambda *a, **kw: [])),
    )
    monkeypatch.setattr("csctl.watch.connect_cryosparc", lambda *a, **kw: cs)

    cfg = CsctlConfig(
        notify=NotifyConfig(provider="bark", bark_url="https://api.day.app/k/"),
        watch=WatchConfig(poll_interval_sec=60, stall_minutes=60, queue_stall_minutes=5),
    )
    rc = run_watch(cfg, "P1", ["J1", "J2"], no_awake=True)
    assert rc == 3
    assert sent == []  # Wake agent for self-heal first, no Bark spam!
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["reason"] == "queued_resources"
    assert payload["job"]["job"] == "J1"
    assert payload["job"]["requested_gpus"] == 6
    assert payload["queued_minutes"] >= 5.0


def test_watch_waiting_inputs_does_not_trigger_queued_resources(monkeypatch, tmp_path: Path, capsys) -> None:
    monkeypatch.setenv("CSCTL_STATE_DIR", str(tmp_path))
    clock = [0.0]
    monkeypatch.setattr("csctl.watch.time.monotonic", lambda: clock[0])

    def fake_sleep(sec: float) -> None:
        clock[0] += sec

    monkeypatch.setattr("csctl.watch.time.sleep", fake_sleep)

    j1 = _FakeJob("J1", "junk_detector_v1", ["running"] * 8 + ["completed"], list(range(9)))
    j2 = _FakeJob("J2", "patch_ctf_estimation_multi", ["queued"] * 8 + ["completed"], [0] * 9)
    j2.model.queue_status = "waiting_inputs"
    j2.model.queue_message = "Waiting because inputs are not ready."

    jobs = {"J1": j1, "J2": j2}
    proj = SimpleNamespace(find_job=lambda u: jobs[u])
    cs = SimpleNamespace(
        find_project=lambda _p: proj,
        api=SimpleNamespace(jobs=SimpleNamespace(get_event_logs=lambda *a, **kw: [])),
    )
    monkeypatch.setattr("csctl.watch.connect_cryosparc", lambda *a, **kw: cs)

    cfg = CsctlConfig(
        notify=NotifyConfig(provider="none"),
        watch=WatchConfig(poll_interval_sec=60, stall_minutes=60, queue_stall_minutes=3),
    )
    rc = run_watch(cfg, "P1", ["J1", "J2"], no_awake=True, bark_done=False)
    assert rc == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["reason"] == "all_completed"


def test_format_watch_line_shows_counts_and_all_running_jobs() -> None:
    from csctl.watch import _format_watch_line

    infos = [
        {"job": "J1", "type": "junk_detector_v1", "status": "completed", "lane": "L1"},
        {
            "job": "J2",
            "type": "patch_ctf_estimation_multi",
            "status": "running",
            "lane": "L1",
            "done": 300,
            "total": 600,
            "rate_per_s": 1.5,
            "eta_s": 200.0,
        },
        {
            "job": "J3",
            "type": "patch_ctf_estimation_multi",
            "status": "running",
            "lane": "L2",
            "done": 100,
            "total": 300,
            "rate_per_s": 0.75,
            "eta_s": 266.0,
        },
        {"job": "J4", "type": "curate_exposures_v2", "status": "queued", "lane": None, "queue_status": "waiting_inputs"},
    ]
    line = _format_watch_line("P1-W1", infos, now_str="12:00:00")
    assert "[12:00:00] P1-W1 done=1/4 run=2 q=1 |" in line
    assert "J2@L1 300/600(50.0%)[1.50/s, ETA 3m20s]" in line
    assert "J3@L2 100/300(33.3%)[0.75/s, ETA 4m26s]" in line

    # Resource-starved queued state
    infos_q = [
        {
            "job": "J2",
            "type": "patch_ctf_estimation_multi",
            "status": "queued",
            "lane": "L1",
            "queue_status": "waiting_resources",
            "queue_message": "Resources needed: GPUs: 6",
        },
        {"job": "J3", "type": "curate_exposures_v2", "status": "queued", "lane": None, "queue_status": "waiting_inputs"},
    ]
    line_q = _format_watch_line("P1-W1", infos_q, now_str="12:01:00")
    assert "done=0/2 run=0 q=2(res=1)" in line_q
    assert "J2@L1 patch_ctf_estimation_multi queued(waiting_resources)" in line_q


def test_extract_job_progress_parses_denoise_micrograph_batches() -> None:
    from csctl.watch import extract_job_progress

    t0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
    events = [
        SimpleNamespace(text="Loaded info for 4000 micrographs", created_at=t0, updated_at=t0),
        SimpleNamespace(text="Processing mics 1200 to 1299", created_at=t0, updated_at=t0),
        SimpleNamespace(text="Done preparing data in 24.1s", created_at=t0, updated_at=t0),
    ]
    job = SimpleNamespace(
        uid="J5",
        type="denoise_train",
        status="running",
        refresh=lambda: None,
        model=SimpleNamespace(
            title="Denoiser",
            queued_to_lane="L1",
            started_at=t0,
            completed_at=None,
            completed_count=0,
            progress=[],
            errors_run=[],
            build_errors=[],
            spec=SimpleNamespace(outputs=SimpleNamespace(root={})),
        ),
    )
    cs = SimpleNamespace(api=SimpleNamespace(jobs=SimpleNamespace(get_event_logs=lambda _p, _j: events)))
    info = extract_job_progress(cs, "P1", job, fetch_tail=True)
    assert info["done"] == 1200
    assert info["total"] == 4000


def test_watch_heartbeat_sends_notification(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CSCTL_STATE_DIR", str(tmp_path))
    monkeypatch.setattr("csctl.watch.time.sleep", lambda _s: None)
    clock = [0.0]

    def fake_mono() -> float:
        clock[0] += 1800.0  # +30 min per tick -> triggers 3600s heartbeat on 2nd poll
        return clock[0]

    monkeypatch.setattr("csctl.watch.time.monotonic", fake_mono)
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "csctl.watch.send_notification",
        lambda _cfg, title, body: sent.append((title, body)) or (True, "ok"),
    )

    j = _FakeJob("J7", "homo_abinit", ["running", "running", "running", "completed"], [10, 20, 30, 40])
    monkeypatch.setattr("csctl.watch.connect_cryosparc", lambda *a, **kw: _fake_cs(j))
    cfg = CsctlConfig(
        notify=NotifyConfig(provider="bark", bark_url="https://api.day.app/k/"),
        watch=WatchConfig(poll_interval_sec=5, stall_minutes=120, heartbeat_sec=3600),
    )
    rc = run_watch(cfg, "P1", ["J7"], workspace_uid="W1", no_awake=True, bark_done=False, lang="en")
    assert rc == 0
    assert len(sent) >= 1
    title, body = sent[0]
    assert "P1-W1" in title
    assert "0/1" in body
    assert "J7 homo_abinit (running)" in body
    assert "iter/cnt=" in body


def test_format_heartbeat_body_with_total_and_eta() -> None:
    from csctl.watch import _format_heartbeat_body

    infos = [
        {"job": "J1", "type": "patch_motion_correction_multi", "status": "completed"},
        {
            "job": "J2",
            "type": "patch_ctf_estimation_multi",
            "status": "running",
            "done": 250,
            "total": 1000,
            "eta_s": 300.0,
        },
    ]
    body_en = _format_heartbeat_body(infos, "en")
    assert "1/2" in body_en
    assert "J2 patch_ctf_estimation_multi (running) 250/1000 (25.0%) | ETA 5m00s" in body_en
    body_zh = _format_heartbeat_body(infos, "zh")
    assert "进度 1/2" in body_zh
    assert "250/1000 (25.0%)" in body_zh

