import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from csctl.config import CsctlConfig, NotifyConfig, WatchConfig
from csctl.state import ProjectStateStore
from csctl.watch import CopySnapshot, evaluate_copy_state, parse_progress_from_logs, run_watch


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
