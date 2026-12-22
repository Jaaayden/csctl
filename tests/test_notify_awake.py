import io
from unittest.mock import MagicMock

from csctl.awake import keep_awake
from csctl.config import NotifyConfig
from csctl.notify import send_notification


def test_notify_none() -> None:
    ok, msg = send_notification(NotifyConfig(provider="none"), "t", "b")
    assert ok and msg == "disabled"


def test_notify_bark_encodes_and_masks(monkeypatch) -> None:
    captured = {}

    class _FakeResp(io.BytesIO):
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=15):
        captured["url"] = req.full_url
        captured["data"] = req.data.decode("utf-8")
        return _FakeResp(b"{}")

    monkeypatch.setattr("csctl.notify.urllib.request.urlopen", fake_urlopen)
    cfg = NotifyConfig(provider="bark", bark_url="https://api.day.app/TOPSECRET/", bark_group="CryoSPARC")
    ok, msg = send_notification(cfg, "P1 Done", "body text")
    assert ok
    assert "TOPSECRET" not in msg
    assert "group=CryoSPARC" in captured["data"]
    assert "title=P1+Done" in captured["data"]


def test_notify_webhook(monkeypatch) -> None:
    captured = {}

    class _FakeResp(io.BytesIO):
        status = 204
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=15):
        captured["data"] = req.data.decode("utf-8")
        return _FakeResp(b"")

    monkeypatch.setattr("csctl.notify.urllib.request.urlopen", fake_urlopen)
    cfg = NotifyConfig(provider="webhook", webhook_url="https://hooks.example.com/abc")
    ok, _ = send_notification(cfg, "T", "B")
    assert ok and '"title": "T"' in captured["data"]


def test_keep_awake_darwin_spawn_and_cleanup(monkeypatch) -> None:
    proc = MagicMock()
    proc.poll.return_value = None
    monkeypatch.setattr("csctl.awake.sys.platform", "darwin")
    monkeypatch.setattr("csctl.awake.shutil.which", lambda _n: "/usr/bin/caffeinate")
    monkeypatch.setattr("csctl.awake.subprocess.Popen", lambda *a, **kw: proc)
    with keep_awake(True):
        pass
    proc.terminate.assert_called_once()
