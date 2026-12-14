"""Idle (activity-based) watchdog for detached ``*.resume`` children.

Real throwaway ``sleep`` children stand in for the CLIs; nothing here starts a
paid model session. Time is simulated through ``check_idle(now=...)`` and
file mtimes instead of real waiting.
"""

import importlib
import os
import stat
import subprocess
import time
import types

import pytest

from mcp_huddle import bus, child_processes, server
from mcp_huddle.delivery import config as delivery_config
from mcp_huddle.delivery import methods, resume_watch
from mcp_huddle.delivery.targets import Target


@pytest.fixture(autouse=True)
def _clean_watches():
    resume_watch._reset_for_tests()
    yield
    resume_watch._reset_for_tests()


def _track(tmp_path, **kw):
    log = tmp_path / "resume.log"
    log.write_text("")
    proc = subprocess.Popen(["sleep", "30"])
    handle = resume_watch.track(proc, method="claude-resume", log_path=log, **kw)
    return proc, handle, log


def _finish(proc):
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)


def test_hung_resume_is_killed_after_idle_window(tmp_path):
    proc, handle, log = _track(tmp_path)
    try:
        assert resume_watch.check_idle(300, now=time.time() + 100) == []  # not idle long enough
        reports = resume_watch.check_idle(300, now=time.time() + 400)
        assert len(reports) == 1
        assert reports[0]["killed"] is True and reports[0]["pid"] == proc.pid
        assert proc.wait(timeout=5) != 0  # SIGTERM delivered
        assert "SIGTERM sent" in log.read_text()
        assert resume_watch.check_idle(300, now=time.time() + 800) == []  # reported once
    finally:
        _finish(proc)


def test_active_resume_with_fresh_log_output_is_not_killed(tmp_path):
    proc, handle, log = _track(tmp_path)
    try:
        t = time.time()
        os.utime(log, (t + 390, t + 390))  # output just before "now"
        assert resume_watch.check_idle(300, now=t + 400) == []
        assert proc.poll() is None
    finally:
        _finish(proc)


def test_active_resume_with_silent_log_but_busy_transcript_is_not_killed(tmp_path):
    # `claude -p` prints nothing until the end: the session transcript is the
    # only sign of life during a long turn.
    transcript_dir = tmp_path / "projects" / "-proj"
    transcript_dir.mkdir(parents=True)
    transcript = transcript_dir / "sess-1.jsonl"
    transcript.write_text("{}\n")
    proc, handle, log = _track(
        tmp_path, session_globs=((tmp_path / "projects", "*/sess-1.jsonl"),),
    )
    try:
        t = time.time()
        os.utime(transcript, (t + 390, t + 390))
        assert resume_watch.check_idle(300, now=t + 400) == []
        assert proc.poll() is None
        os.utime(transcript, (t - 1000, t - 1000))  # transcript goes quiet too
        assert len(resume_watch.check_idle(300, now=t + 400)) == 1
        assert proc.wait(timeout=5) != 0
    finally:
        _finish(proc)


def test_kill_disabled_reports_once_without_signalling(tmp_path):
    proc, handle, log = _track(tmp_path)
    try:
        reports = resume_watch.check_idle(300, kill=False, now=time.time() + 400)
        assert len(reports) == 1 and reports[0]["killed"] is False
        assert proc.poll() is None
        assert resume_watch.check_idle(300, kill=False, now=time.time() + 800) == []
    finally:
        _finish(proc)


def test_watch_is_cleaned_up_when_child_exits(tmp_path):
    log = tmp_path / "r.log"
    log.write_text("")
    proc = subprocess.Popen(["sleep", "0.2"])
    resume_watch.track(proc, method="codex-resume", log_path=log)
    deadline = time.time() + 5
    while resume_watch._WATCHES and time.time() < deadline:
        time.sleep(0.05)
    assert not resume_watch._WATCHES
    assert proc.returncode is not None  # reaped, no zombie


def test_zero_window_disables_check(tmp_path):
    proc, handle, log = _track(tmp_path)
    try:
        assert resume_watch.check_idle(0, now=time.time() + 10**6) == []
        assert proc.poll() is None
    finally:
        _finish(proc)


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("claude", "codex"):
        script = bin_dir / name
        script.write_text("#!/bin/sh\nsleep 30\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("MCP_HUDDLE_DELIVERY_DETACHED_GRACE", "0")
    monkeypatch.setenv("MCP_HUDDLE_DELIVERY_CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("MCP_HUDDLE_DELIVERY_CLAUDE_SESSIONS_DIR", str(tmp_path / "claude" / "sessions"))
    return tmp_path


def _kill_all():
    for w in list(resume_watch._WATCHES.values()):
        child_processes.terminate("", w.handle)


def test_codex_resume_is_tracked_with_session_transcript(fake_cli):
    sess = fake_cli / "codex" / "sessions" / "2026" / "12" / "14"
    sess.mkdir(parents=True)
    rollout = sess / "rollout-2026-12-14T00-00-00-th-live.jsonl"
    rollout.write_text("{}\n")
    try:
        res = methods.codex_resume(Target(harness="codex", id="th-live"), "<m>", delivery_config.DeliveryConfig({}))
        assert res.ok is True
        assert len(resume_watch._WATCHES) == 1
        t = time.time()
        os.utime(rollout, (t + 390, t + 390))
        assert resume_watch.check_idle(300, now=t + 400) == []  # active via transcript
        os.utime(rollout, (t - 1000, t - 1000))
        assert len(resume_watch.check_idle(300, now=t + 400)) == 1  # hung
    finally:
        _kill_all()


def test_sweep_kills_hung_resume_and_posts_room_notice(fake_cli, monkeypatch):
    monkeypatch.setenv("MCP_HUDDLE_HOME", str(fake_cli / "huddle"))
    isolated_bus = importlib.reload(bus)
    monkeypatch.setattr(server, "bus", isolated_bus)
    monkeypatch.setattr(server, "WAKE_STUCK_SECS", 1)
    monkeypatch.setattr(server, "STUCK_KILL_ENABLED", True)
    room_id = isolated_bus.create_room("R", "Claude", 0, "/tmp/project", "session-1")
    try:
        from mcp_huddle import delivery
        out = delivery.message_send(
            "codex:11111111-2222-3333-4444-555555555555", "hi", mode="codex.resume",
            notice_room_id=room_id,
        )
        assert '"delivered": true' in out
        (watch,) = resume_watch._WATCHES.values()
        pid = watch.pid
        fake_time = types.SimpleNamespace(time=lambda: watch.started_at + 50)
        monkeypatch.setattr(resume_watch, "time", fake_time)
        assert server._check_stuck_resumes() == [f"codex-resume@{pid}"]
        messages = [m for m in isolated_bus._load_messages(room_id) if m.get("kind") == "system"]
        assert any("SIGTERM отправлен" in m["body"] and str(pid) in m["body"] for m in messages)
        monkeypatch.setattr(resume_watch, "time", time)
        deadline = time.time() + 5
        while resume_watch._WATCHES and time.time() < deadline:
            time.sleep(0.05)
        assert not resume_watch._WATCHES  # killed child was reaped and untracked
    finally:
        _kill_all()
