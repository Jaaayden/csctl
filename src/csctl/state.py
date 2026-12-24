"""Atomic project state persistence for idempotent notifications & live status boards."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from csctl.config import chmod_private, default_state_dir


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    chmod_private(path.parent, is_dir=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
        chmod_private(path, is_dir=False)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class ProjectStateStore:
    """Tracks notified events and metadata per CryoSPARC project."""

    def __init__(self, project_uid: str, state_dir: Path | None = None) -> None:
        self.project_uid = project_uid.upper()
        self.state_dir = state_dir or default_state_dir()
        self.state_path = self.state_dir / f"{self.project_uid}_state.json"
        self.status_md_path = self.state_dir / f"{self.project_uid}_status.md"
        self.data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        if self.state_path.exists():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    loaded.setdefault("project_uid", self.project_uid)
                    loaded.setdefault("notified_events", {})
                    loaded.setdefault("last_jobs", {})
                    return loaded
            except Exception:
                pass
        return {
            "project_uid": self.project_uid,
            "notified_events": {},
            "last_jobs": {},
            "updated_at": utc_now_iso(),
        }

    def save(self) -> None:
        self.data["updated_at"] = utc_now_iso()
        _atomic_write_text(
            self.state_path,
            json.dumps(self.data, ensure_ascii=False, indent=2, default=str) + "\n",
        )

    def event_key(self, job_uid: str, status: str) -> str:
        return f"{job_uid.upper()}:{status.lower()}"

    def is_notified(self, job_uid: str, status: str) -> bool:
        return self.event_key(job_uid, status) in self.data.get("notified_events", {})

    def mark_notified(self, job_uid: str, status: str, note: str = "") -> None:
        self.data.setdefault("notified_events", {})[self.event_key(job_uid, status)] = {
            "ts": utc_now_iso(),
            "note": note,
        }

    def update_job_snapshot(self, job_uid: str, info: dict[str, Any]) -> None:
        self.data.setdefault("last_jobs", {})[job_uid.upper()] = info

    def write_status_md(self, markdown_text: str, custom_path: Path | None = None) -> Path:
        target = custom_path or self.status_md_path
        _atomic_write_text(target, markdown_text)
        return target
