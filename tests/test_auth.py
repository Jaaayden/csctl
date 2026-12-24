from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from csctl.cli import main as cli_main
from csctl.client import (
    DEFAULT_LOGIN_DAYS,
    MAX_LOGIN_SECONDS,
    inspect_auth_session,
    resolve_login_expires,
)
from csctl.config import InstanceConfig


def _write_auth_file(path: Path, payload: dict[str, Any]) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_resolve_login_expires() -> None:
    assert DEFAULT_LOGIN_DAYS == 365
    assert MAX_LOGIN_SECONDS == 31_536_000
    assert resolve_login_expires() == 31_536_000
    assert resolve_login_expires(days=30) == 30 * 86400
    assert resolve_login_expires(expires=3600) == 3600

    with pytest.raises(ValueError, match="Cannot specify both"):
        resolve_login_expires(days=10, expires=3600)

    for bad_days in (0, -1, 366):
        with pytest.raises(ValueError):
            resolve_login_expires(days=bad_days)

    for bad_secs in (0, -10, MAX_LOGIN_SECONDS + 1):
        with pytest.raises(ValueError):
            resolve_login_expires(expires=bad_secs)


def test_cli_login_defaults_and_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: list[Any] = []

    def _fake_login(ns: Any) -> None:
        captured.append(ns)

    monkeypatch.setattr("cryosparc.cli.login", _fake_login)
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[instance]\nbase_url = "http://cryo.example.local:39000"\nemail = "demo@example.local"\n',
        encoding="utf-8",
    )

    assert cli_main(["--config", str(cfg_file), "login"]) == 0
    assert captured[-1].url == "http://cryo.example.local:39000"
    assert captured[-1].email == "demo@example.local"
    assert captured[-1].expires == 31_536_000

    assert cli_main(["--config", str(cfg_file), "login", "--days", "90"]) == 0
    assert captured[-1].expires == 90 * 86400

    assert cli_main(["--config", str(cfg_file), "login", "--expires", "7200"]) == 0
    assert captured[-1].expires == 7200


def test_inspect_auth_session_states_and_redaction(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CRYOSPARC_EMAIL", raising=False)
    monkeypatch.delenv("CRYOSPARC_PASSWORD", raising=False)
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    fake_token = "FAKE_TOKEN_SHOULD_NOT_LEAK"
    url = "http://cryo.example.local:39000"
    cfg = InstanceConfig(base_url=url)

    # Long-lived valid token
    p_valid = _write_auth_file(
        tmp_path / "valid.json",
        {
            url: {
                "user@example.local": {
                    "token": {"access_token": fake_token, "token_type": "bearer"},
                    "expires": (now + timedelta(days=360)).isoformat().replace("+00:00", "Z"),
                }
            }
        },
    )
    info = inspect_auth_session(cfg, auth_path=p_valid, now=now)
    assert info["source"] == "cached_token"
    assert info["has_session"] is True
    assert info["expired"] is False
    assert info["expiring_soon"] is False
    assert info["days_remaining"] == 360.0
    serialized = json.dumps(info)
    assert fake_token not in serialized
    assert "user@example.local" not in serialized

    # Trailing slash mismatch still matches
    cfg_slash = InstanceConfig(base_url=url + "/")
    info_slash = inspect_auth_session(cfg_slash, auth_path=p_valid, now=now)
    assert info_slash["source"] == "cached_token"
    assert info_slash["days_remaining"] == 360.0

    # Expiring soon (3 days remaining)
    p_soon = _write_auth_file(
        tmp_path / "soon.json",
        {
            url: {
                "user@example.local": {
                    "token": {"access_token": fake_token, "token_type": "bearer"},
                    "expires": (now + timedelta(days=3)).isoformat(),
                }
            }
        },
    )
    info_soon = inspect_auth_session(cfg, auth_path=p_soon, now=now)
    assert info_soon["has_session"] is True
    assert info_soon["expired"] is False
    assert info_soon["expiring_soon"] is True
    assert info_soon["days_remaining"] == 3.0

    # Expired (1 day ago)
    p_exp = _write_auth_file(
        tmp_path / "expired.json",
        {
            url: {
                "user@example.local": {
                    "token": {"access_token": fake_token, "token_type": "bearer"},
                    "expires": (now - timedelta(days=1)).isoformat(),
                }
            }
        },
    )
    info_exp = inspect_auth_session(cfg, auth_path=p_exp, now=now)
    assert info_exp["has_session"] is False
    assert info_exp["expired"] is True
    assert info_exp["expiring_soon"] is True
    assert info_exp["days_remaining"] == 0.0

    # Missing file
    info_none = inspect_auth_session(cfg, auth_path=tmp_path / "missing.json", now=now)
    assert info_none["source"] == "none"
    assert info_none["has_session"] is False

    # Config password fallback
    cfg_pw = InstanceConfig(base_url=url, email="demo@example.local", password="secret")
    assert inspect_auth_session(cfg_pw, auth_path=tmp_path / "missing.json", now=now)["source"] == "config_password"

    # Env password fallback
    monkeypatch.setenv("CRYOSPARC_EMAIL", "env@example.local")
    monkeypatch.setenv("CRYOSPARC_PASSWORD", "env-secret")
    assert inspect_auth_session(cfg, auth_path=tmp_path / "missing.json", now=now)["source"] == "env_password"


def test_cli_doctor_reports_auth_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[instance]\nbase_url = "http://cryo.example.local:39000"\n\n'
        '[[lanes]]\nname = "laneA"\n',
        encoding="utf-8",
    )
    fake_cs = SimpleNamespace(
        get_lanes=lambda: [SimpleNamespace(name="laneA")],
        get_targets=lambda: [],
        api=SimpleNamespace(resources=SimpleNamespace(find_nodes=lambda: [])),
    )
    monkeypatch.setattr("csctl.cli.connect_cryosparc", lambda *a, **kw: fake_cs)
    monkeypatch.setattr(
        "csctl.cli.query_lane_gpu_via_api",
        lambda lane, *a, **kw: SimpleNamespace(
            name=lane.name, ssh_host="", ok=True, free_count=2, total_gpus=4, error="", source="cryosparc_api"
        ),
    )
    monkeypatch.setattr(
        "csctl.cli.inspect_auth_session",
        lambda *a, **kw: {
            "source": "cached_token",
            "has_session": True,
            "expired": False,
            "expires_at": "2027-01-01T12:00:00+00:00",
            "days_remaining": 3.0,
            "expiring_soon": True,
            "warn_days": 7.0,
        },
    )

    rc = cli_main(["--config", str(cfg_file), "doctor"])
    assert rc == 0
    text_out = capsys.readouterr().out
    assert "- auth: token expires in 3.0d (2027-01-01)" in text_out
    assert "[EXPIRING SOON" in text_out

    rc_json = cli_main(["--config", str(cfg_file), "--json", "doctor"])
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["ok"] is True
    assert parsed["auth_session"]["days_remaining"] == 3.0
    assert parsed["auth_session"]["expiring_soon"] is True
