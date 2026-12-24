"""CryoSPARC API client wrapper, retry helper, and hardened SSH runner."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

from cryosparc.tools import CryoSPARC

from csctl.config import InstanceConfig, LaneConfig

T = TypeVar("T")

DEFAULT_LOGIN_DAYS = 365
MAX_LOGIN_SECONDS = 365 * 86400  # 31_536_000 (CryoSPARC v5 API maximum)
DEFAULT_AUTH_WARN_DAYS = 7.0


def resolve_login_expires(days: float | None = None, expires: int | None = None) -> int:
    """Resolve CryoSPARC login token lifetime in seconds (default 365 days, max 365 days)."""
    if days is not None and expires is not None:
        raise ValueError("Cannot specify both --days and --expires.")
    if expires is not None:
        secs = int(expires)
        if not (1 <= secs <= MAX_LOGIN_SECONDS):
            raise ValueError(
                f"Invalid --expires value {secs}: must be between 1 and {MAX_LOGIN_SECONDS} seconds (365 days max)."
            )
        return secs
    d = float(DEFAULT_LOGIN_DAYS if days is None else days)
    secs = int(round(d * 86400))
    if not (1 <= secs <= MAX_LOGIN_SECONDS):
        raise ValueError(
            f"Invalid --days value {d:g}: must result in between 1 and {MAX_LOGIN_SECONDS} seconds ({DEFAULT_LOGIN_DAYS} days max)."
        )
    return secs


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def inspect_auth_session(
    cfg: InstanceConfig,
    *,
    auth_path: Path | None = None,
    now: datetime | None = None,
    warn_days: float = DEFAULT_AUTH_WARN_DAYS,
) -> dict[str, Any]:
    """Inspect auth source and cached token expiry without reading or exposing tokens/emails."""
    base_res = {
        "has_session": False,
        "expired": False,
        "expires_at": None,
        "days_remaining": None,
        "expiring_soon": False,
        "warn_days": warn_days,
    }
    if cfg.email and cfg.password:
        return {"source": "config_password", **base_res, "has_session": True}
    if os.environ.get("CRYOSPARC_EMAIL") and os.environ.get("CRYOSPARC_PASSWORD"):
        return {"source": "env_password", **base_res, "has_session": True}

    path = auth_path
    if path is None:
        try:
            from cryosparc.auth import get_default_auth_config_path

            path = get_default_auth_config_path()
        except Exception:
            path = None

    if path is not None and path.exists():
        try:
            raw_data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            raw_data = None
        if isinstance(raw_data, dict):
            base_url = cfg.base_url.strip()
            user_map: Any = raw_data.get(base_url)
            if not isinstance(user_map, dict):
                norm_url = base_url.rstrip("/")
                for k, v in raw_data.items():
                    if isinstance(k, str) and k.rstrip("/") == norm_url and isinstance(v, dict):
                        user_map = v
                        break
            if isinstance(user_map, dict) and user_map:
                if cfg.email:
                    entries = [user_map[cfg.email]] if cfg.email in user_map else []
                else:
                    entries = list(user_map.values())
                now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
                valid_dt: datetime | None = None
                latest_expired_dt: datetime | None = None
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    # Only inspect expiration timestamp; never read access_token or user email.
                    exp_dt = _parse_iso_utc(entry.get("expires"))
                    if exp_dt is None:
                        continue
                    if (exp_dt - now_utc).total_seconds() > 0:
                        valid_dt = exp_dt
                        break
                    if latest_expired_dt is None or exp_dt > latest_expired_dt:
                        latest_expired_dt = exp_dt
                chosen_dt = valid_dt or latest_expired_dt
                if chosen_dt is not None:
                    remaining_s = (chosen_dt - now_utc).total_seconds()
                    if remaining_s <= 0:
                        return {
                            "source": "cached_token",
                            "has_session": False,
                            "expired": True,
                            "expires_at": chosen_dt.isoformat(),
                            "days_remaining": 0.0,
                            "expiring_soon": True,
                            "warn_days": warn_days,
                        }
                    days_rem = round(remaining_s / 86400.0, 1)
                    return {
                        "source": "cached_token",
                        "has_session": True,
                        "expired": False,
                        "expires_at": chosen_dt.isoformat(),
                        "days_remaining": days_rem,
                        "expiring_soon": days_rem <= warn_days,
                        "warn_days": warn_days,
                    }

    if cfg.license:
        return {"source": "config_license", **base_res, "has_session": True}
    return {"source": "none", **base_res}


def connect_cryosparc(cfg: InstanceConfig, *, timeout: int | None = None) -> CryoSPARC:
    """Connect to CryoSPARC using cached auth when credentials are omitted."""
    kwargs: dict[str, object] = {
        "timeout": int(timeout if timeout is not None else cfg.timeout),
    }
    if cfg.email:
        kwargs["email"] = cfg.email
    if cfg.password:
        kwargs["password"] = cfg.password
    if cfg.license:
        kwargs["license"] = cfg.license
    return CryoSPARC(cfg.base_url, **kwargs)  # type: ignore[arg-type]


def with_retry(
    fn: Callable[[], T],
    *,
    tries: int = 4,
    delay: float = 2.0,
    backoff: float = 1.5,
) -> T:
    last_exc: Exception | None = None
    cur_delay = delay
    for attempt in range(tries):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt == tries - 1:
                raise
            time.sleep(cur_delay)
            cur_delay *= backoff
    assert last_exc is not None
    raise last_exc


def ssh_run(
    ssh_host: str,
    remote_cmd: str,
    *,
    timeout: int = 30,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a command over cross-platform SSH with strict timeouts."""
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
        ssh_host,
        remote_cmd,
    ]
    return subprocess.run(
        cmd,
        input=stdin_text,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def scp_from(
    ssh_host: str,
    remote_path: str,
    local_path: str,
    *,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    """Copy a file from remote host over scp with strict timeouts."""
    cmd = [
        "scp",
        "-q",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
        f"{ssh_host}:{remote_path}",
        local_path,
    ]
    return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)


def resolve_lane_target(cs: Any, lane_name: str, *, fallback: str | None = None) -> str:
    """Resolve CryoSPARC target name for a lane via cs.get_targets(), with fallback."""
    get_targets = getattr(cs, "get_targets", None)
    if callable(get_targets):
        try:
            targets = list(get_targets(lane=lane_name))
            if targets:
                t = targets[0]
                name = getattr(t, "name", None) or getattr(t, "hostname", None)
                if name:
                    return str(name)
        except Exception:
            pass
    return fallback or lane_name


def resolve_remote_python(lane: LaneConfig, *, worker_bin_path: str | None = None) -> str:
    """Return configured remote Python or probe CryoSPARC/system Pythons on the lane host."""
    if lane.remote_python:
        return lane.remote_python
    if not lane.ssh_host:
        return "python3"
    seed_cands: list[str] = []
    if worker_bin_path:
        # e.g. /path/to/cryosparc_worker/bin/cryosparcw -> /path/to/cryosparc_worker
        parts = worker_bin_path.rstrip("/").rsplit("/", 2)
        if len(parts) == 3 and parts[1] == "bin":
            root = parts[0]
            seed_cands.extend(
                [
                    f"{root}/.pixi/envs/worker/bin/python",
                    f"{root}/deps/anaconda/envs/cryosparc_worker_env/bin/python",
                ]
            )
    seed_str = " ".join(shlex.quote(p) for p in seed_cands)
    probe_cmd = (
        f'cands="{seed_str}"; '
        'for binname in cryosparcw cryosparcm; do '
        '  b="$(command -v "$binname" 2>/dev/null || true)"; '
        '  if [ -n "$b" ]; then '
        '    root="$(dirname "$(dirname "$(readlink -f "$b" 2>/dev/null || echo "$b")")")"; '
        '    cands="$cands $root/.pixi/envs/worker/bin/python $root/.pixi/envs/master/bin/python '
        '$root/deps/anaconda/envs/cryosparc_worker_env/bin/python '
        '$root/deps/anaconda/envs/cryosparc_master_env/bin/python"; '
        '  fi; '
        'done; '
        'cands="$cands $(command -v python3 2>/dev/null || true) $(command -v python 2>/dev/null || true)"; '
        'for py in $cands; do '
        '  if [ -n "$py" ] && [ -x "$py" ]; then '
        '    "$py" -c "import numpy, scipy, matplotlib, PIL" >/dev/null 2>&1 && { echo "$py"; exit 0; }; '
        '  fi; '
        'done; command -v python3 || echo python3'
    )
    res = ssh_run(lane.ssh_host, probe_cmd, timeout=20)
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip().splitlines()[-1].strip()
    return "python3"


def pick_ssh_lane(lanes: list[LaneConfig], data_path: str | None = None, preferred: str | None = None) -> LaneConfig:
    """Pick a lane that has ssh_host configured."""
    if preferred:
        for l in lanes:
            if l.name == preferred:
                if not l.ssh_host:
                    raise RuntimeError(f"Lane {preferred!r} has no ssh_host configured.")
                return l
        raise RuntimeError(f"Lane {preferred!r} not found in configuration.")

    ssh_lanes = [l for l in lanes if l.ssh_host]
    if not ssh_lanes:
        raise RuntimeError("No lane with ssh_host configured in config.toml.")

    if data_path:
        norm = data_path.rstrip("/")
        for l in ssh_lanes:
            for p in l.local_paths:
                pp = p.rstrip("/")
                if norm == pp or norm.startswith(pp + "/"):
                    return l
        shared_matches = [
            l for l in ssh_lanes
            if any(norm == p.rstrip("/") or norm.startswith(p.rstrip("/") + "/") for p in l.shared_paths)
        ]
        if shared_matches:
            return sorted(shared_matches, key=lambda x: x.shared_priority, reverse=True)[0]

    return sorted(ssh_lanes, key=lambda x: x.shared_priority, reverse=True)[0]
