"""Cross-platform idle sleep prevention context manager."""

from __future__ import annotations

import contextlib
import ctypes
import shutil
import subprocess
import sys
from typing import Iterator

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


@contextlib.contextmanager
def keep_awake(enabled: bool = True, reason: str = "csctl CryoSPARC watch") -> Iterator[None]:
    """Prevent OS idle sleep while a long-running watcher is active."""
    if not enabled:
        yield
        return

    proc: subprocess.Popen[bytes] | None = None
    win_active = False

    try:
        if sys.platform == "darwin" and shutil.which("caffeinate"):
            try:
                proc = subprocess.Popen(
                    ["caffeinate", "-is"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                proc = None
        elif sys.platform == "win32":
            try:
                kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
                win_active = True
            except Exception:
                win_active = False
        elif sys.platform.startswith("linux") and shutil.which("systemd-inhibit"):
            try:
                proc = subprocess.Popen(
                    [
                        "systemd-inhibit",
                        "--what=idle",
                        "--who=csctl",
                        f"--why={reason}",
                        "--mode=block",
                        "sleep",
                        "infinity",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                proc = None

        yield
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if win_active:
            try:
                kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                kernel32.SetThreadExecutionState(ES_CONTINUOUS)
            except Exception:
                pass
