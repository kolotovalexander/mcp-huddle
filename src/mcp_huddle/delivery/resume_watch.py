"""Activity-based idle watchdog for detached ``*.resume`` children.

A resume started by ``message_send`` has no 900 s hard timeout: a long turn
may run for hours. The only thing that stops a *hung* one is this module. It
mirrors the wake watchdog in ``server.py`` (``_check_stuck_wakes``): the
child is signalled only when it shows no sign of life for ``stuck_secs``;
a long but active resume is never killed.

Signs of life (latest mtime wins):
  * the per-resume log (``delivery/logs/<label>-<ms>.log``) the child streams
    stdout/stderr into;
  * the target session's own transcript file, when its location is known
    (Claude ``projects/*/<id>.jsonl``, Codex ``sessions/*/*/*/rollout-*<id>.jsonl``).
    ``claude -p`` prints nothing until the turn ends, so its log alone would
    look idle during a long, busy turn.

Ownership reuses :mod:`mcp_huddle.child_processes` (exact ``Popen``, no PID
signalling), keyed under the empty room id so closing a Huddle room never
kills a resume. ``notice_room`` optionally names the room that should get a
notice when a resume is killed (set by ``message_send`` from its ``room_id``).
"""

from __future__ import annotations

import contextvars
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .. import child_processes

# Room that receives the "killed" notice for resumes started in this context.
notice_room: contextvars.ContextVar[str] = contextvars.ContextVar(
    "huddle_resume_notice_room", default="",
)

_ROOM = ""  # child_processes key; "" is never closed by close_room()


@dataclass
class _Watch:
    handle: str
    method: str
    pid: int
    log_path: Path
    started_at: float
    room_id: str = ""
    # (directory, glob pattern) pairs naming the session's own transcript.
    session_globs: tuple = ()
    reported: bool = False


_LOCK = threading.Lock()
_WATCHES: dict[str, _Watch] = {}


def track(
    proc: subprocess.Popen, *, method: str, log_path: Path,
    session_globs: tuple = (),
) -> str:
    """Register a still-running resume child and start its reaper thread."""
    handle = child_processes.register(proc, _ROOM)
    watch = _Watch(
        handle=handle, method=method, pid=proc.pid, log_path=Path(log_path),
        started_at=time.time(), room_id=notice_room.get(),
        session_globs=tuple(session_globs),
    )
    with _LOCK:
        _WATCHES[handle] = watch
    threading.Thread(target=_reap, args=(handle,), daemon=True).start()
    return handle


def _reap(handle: str) -> None:
    try:
        child_processes.wait(_ROOM, handle)  # reaps: no zombie
    finally:
        with _LOCK:
            _WATCHES.pop(handle, None)


def _mtime(path) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def _last_activity(watch: _Watch) -> float:
    latest = max(watch.started_at, _mtime(watch.log_path))
    for directory, pattern in watch.session_globs:
        try:
            for hit in Path(directory).glob(pattern):
                latest = max(latest, _mtime(hit))
        except OSError:
            continue
    return latest


def check_idle(
    stuck_secs: float, kill: bool = True, now: Optional[float] = None,
) -> list[dict]:
    """Return one report per resume newly found idle for ``stuck_secs``.

    With ``kill`` the exact owned child is sent SIGTERM; the reaper thread
    then cleans up on exit. Each resume is reported at most once.
    """
    if stuck_secs <= 0:
        return []
    now = time.time() if now is None else now
    with _LOCK:
        watches = list(_WATCHES.values())
    reports: list[dict] = []
    for watch in watches:
        if watch.reported:
            continue
        if child_processes.state(_ROOM, watch.handle) != "alive":
            continue
        idle = now - _last_activity(watch)
        if idle < stuck_secs:
            continue
        watch.reported = True
        sent = kill and child_processes.terminate(_ROOM, watch.handle) == "sent"
        note = (f"[huddle] resume idle ~{int(idle // 60)} min, no output; "
                + ("SIGTERM sent" if sent else "not killed"))
        try:
            with open(watch.log_path, "ab") as fh:
                fh.write((note + "\n").encode())
        except OSError:
            pass
        reports.append({
            "handle": watch.handle, "method": watch.method, "pid": watch.pid,
            "log_path": str(watch.log_path), "room_id": watch.room_id,
            "idle_secs": int(idle), "total_secs": int(now - watch.started_at),
            "killed": sent,
        })
    return reports


def _reset_for_tests() -> None:
    with _LOCK:
        _WATCHES.clear()
