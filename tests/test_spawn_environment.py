from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_huddle import child_processes, spawn


def _secret_markers(monkeypatch) -> None:
    monkeypatch.setenv("AUDIT_UNRELATED_SECRET", "must-not-pass")
    monkeypatch.setenv("GH_TOKEN", "must-not-pass")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "must-not-pass")


@pytest.mark.parametrize("store", ["sqlite", "file"])
def test_spawn_environment_preserves_message_store_mode_without_secrets(
    monkeypatch, store: str,
) -> None:
    _secret_markers(monkeypatch)
    monkeypatch.setenv("MCP_HUDDLE_MESSAGE_STORE", store)

    env = spawn._spawn_environment({"name": "runner", "cmd": ["runner"]})

    assert env["MCP_HUDDLE_MESSAGE_STORE"] == store
    assert "AUDIT_UNRELATED_SECRET" not in env
    assert "GH_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env


def test_initial_spawn_passes_only_baseline_and_explicit_provider_env(
    monkeypatch, tmp_path: Path
) -> None:
    captured = {}
    _secret_markers(monkeypatch)
    monkeypatch.setenv("TEST_PROVIDER_KEY", "provider-value")
    monkeypatch.setenv("EXPLICIT_TOOL_CONFIG", "config-value")
    monkeypatch.setenv("MCP_HUDDLE_HOME", str(tmp_path / "huddle"))

    def fake_popen(*args, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(pid=1234, poll=lambda: None)

    monkeypatch.setattr(spawn.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(spawn, "_reap_in_background", lambda *a, **k: None)
    spec: spawn.SpawnSpec = {
        "name": "Provider",
        "cmd": ["runner", "--api-key-env", "TEST_PROVIDER_KEY", "{brief}"],
        "enabled": True,
        "pass_env": ["EXPLICIT_TOOL_CONFIG"],
    }

    spawn.spawn_agent(spec, "review", str(tmp_path), tmp_path / "logs")

    env = captured["env"]
    assert env["TEST_PROVIDER_KEY"] == "provider-value"
    assert env["EXPLICIT_TOOL_CONFIG"] == "config-value"
    assert env["MCP_HUDDLE_HOME"] == str(tmp_path / "huddle")
    assert "AUDIT_UNRELATED_SECRET" not in env
    assert "GH_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env


def test_codex_resume_uses_sanitized_environment(monkeypatch, tmp_path: Path) -> None:
    captured = {}
    _secret_markers(monkeypatch)
    monkeypatch.setenv("MCP_HUDDLE_HOME", str(tmp_path / "huddle"))

    def fake_popen(*args, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(pid=4321)

    monkeypatch.setattr(spawn.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(spawn, "_reap_in_background", lambda *a, **k: None)
    spawn.codex_resume("thread-id", "prompt", str(tmp_path), str(tmp_path / "codex.jsonl"))

    env = captured["env"]
    assert env["MCP_HUDDLE_HOME"] == str(tmp_path / "huddle")
    assert "AUDIT_UNRELATED_SECRET" not in env
    assert "GH_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env


def test_codex_resume_retained_fallback_does_not_report_spawn_failure(
    monkeypatch, tmp_path: Path,
) -> None:
    callbacks = []

    class LiveProc:
        pid = 4_322
        returncode = None

        def poll(self):
            return self.returncode

    proc = LiveProc()

    class UnstartableThread:
        def __init__(self, *, target, name, daemon):
            self.name = name

        def start(self):
            raise RuntimeError("fallback Thread.start failed")

    monkeypatch.setattr(spawn.subprocess, "Popen", lambda *a, **kw: proc)
    monkeypatch.setattr(spawn.threading, "Thread", UnstartableThread)
    monkeypatch.setattr(
        spawn, "_reap_in_background",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("reaper setup failed")),
    )
    monkeypatch.setattr(spawn, "_terminate_unregistered_child", lambda *a, **kw: False)

    pid = spawn.codex_resume(
        "thread-id", "prompt", str(tmp_path), str(tmp_path / "codex.jsonl"),
        on_exit=callbacks.append, process_handle="codex-fallback",
    )

    assert pid == proc.pid
    assert child_processes.owns_exact(proc, "", "codex-fallback") is True
    proc.returncode = 0
    spawn._drain_background_for_tests(timeout=1)
    assert callbacks == [0]


def test_codex_resume_registry_failure_retains_direct_popen_lifecycle(
    monkeypatch, tmp_path: Path,
) -> None:
    callbacks = []

    class LiveProc:
        pid = 4_323
        returncode = None

        def poll(self):
            return self.returncode

    proc = LiveProc()
    monkeypatch.setattr(spawn.subprocess, "Popen", lambda *a, **kw: proc)
    monkeypatch.setattr(
        child_processes, "register",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("registry unavailable")),
    )
    monkeypatch.setattr(spawn, "_terminate_unregistered_child", lambda *a, **kw: False)

    pid = spawn.codex_resume(
        "thread-id", "prompt", str(tmp_path), str(tmp_path / "codex.jsonl"),
        on_exit=callbacks.append, process_handle="codex-unowned",
    )

    assert pid == proc.pid
    assert callbacks == []
    assert child_processes.owns_exact(proc, "", "codex-unowned") is False
    proc.returncode = 0
    spawn._drain_background_for_tests(timeout=1)
    assert callbacks == [0]


def test_claude_subscription_only_rejects_api_override_and_strips_env(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-never-pass")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.example.com")
    monkeypatch.setenv("CLAUDE_CODE_API_KEY_HELPER", "/bin/false")

    with pytest.raises(spawn.AgentSpawnError, match="paid API env override"):
        spawn._spawn_environment(
            {"name": "Claude", "cmd": ["claude", "-p", "{brief}"],
             "pass_env": ["ANTHROPIC_API_KEY"]},
            ["claude", "-p", "hi"],
        )

    env = spawn._spawn_environment(
        {"name": "Claude", "cmd": ["claude", "-p", "{brief}"]},
        ["claude", "-p", "hi"],
    )
    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_BASE_URL" not in env
    assert "CLAUDE_CODE_API_KEY_HELPER" not in env


def test_claude_require_subscription_flag_fails_closed(monkeypatch, tmp_path):
    import json
    spawn._PROBE_CACHE.clear()
    monkeypatch.setenv("MCP_HUDDLE_CLAUDE_REQUIRE_SUBSCRIPTION", "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg-fail"))
    monkeypatch.setattr(
        spawn.subprocess, "run",
        lambda *a, **kw: SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"loggedIn": True, "authMethod": "api_key", "apiProvider": "firstParty"}),
        ),
    )
    monkeypatch.setattr(spawn.subprocess, "Popen", lambda *a, **kw: pytest.fail("must not spawn"))
    spec = {"name": "Claude", "cmd": ["claude", "-p", "{brief}"], "enabled": True}
    with pytest.raises(spawn.AgentSpawnError, match="claude.ai subscription"):
        spawn.spawn_agent(spec, "hi", str(tmp_path), tmp_path / "logs")

    spawn._PROBE_CACHE.clear()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg-ok"))
    monkeypatch.setattr(
        spawn.subprocess, "run",
        lambda *a, **kw: SimpleNamespace(
            returncode=0,
            stdout=json.dumps({
                "loggedIn": True, "authMethod": "claude.ai",
                "apiProvider": "firstParty", "subscriptionType": "pro",
            }),
        ),
    )
    monkeypatch.setattr(spawn.subprocess, "Popen", lambda *a, **kw: SimpleNamespace(pid=777, poll=lambda: None))
    monkeypatch.setattr(spawn, "_reap_in_background", lambda *a, **kw: None)
    pid, _, _ = spawn.spawn_agent(spec, "hi", str(tmp_path), tmp_path / "logs")
    assert pid == 777


def test_claude_and_codex_mcp_url_bearer_token_and_organizer_denies(monkeypatch, tmp_path):
    import json
    claude_spec = {
        "name": "Claude Opus",
        "cmd": ["claude", "-p", "{brief}"],
        "model": "opus",
        "mcp_url": "http://127.0.0.1:45303/mcp",
        "pass_env": ["MCP_HUDDLE_TOKEN"],
        "enabled": True,
    }
    ro_spec = spawn._apply_readonly(claude_spec)
    argv, _ = spawn._resolve_spawn_args(ro_spec, "hello", tmp_path)
    assert "--strict-mcp-config" in argv
    cfg = json.loads(argv[argv.index("--mcp-config") + 1])
    assert cfg == {
        "mcpServers": {
            "huddle": {
                "type": "http",
                "url": "http://127.0.0.1:45303/mcp",
                "headers": {"Authorization": "Bearer ${MCP_HUDDLE_TOKEN}"},
            }
        }
    }
    disallowed = argv[argv.index("--disallowedTools") + 1].split(",")
    assert "Bash" in disallowed
    assert "mcp__huddle__room_create" in disallowed
    assert "mcp__huddle__message_send" in disallowed

    codex_spec = {
        "name": "Codex",
        "cmd": ["codex", "-a", "never", "exec", "{brief}"],
        "model": "gpt-6-luna",
        "mcp_url": "http://127.0.0.1:45303/mcp",
        "pass_env": ["MCP_HUDDLE_TOKEN"],
        "enabled": True,
    }
    codex_argv, _ = spawn._resolve_spawn_args(spawn._apply_readonly(codex_spec), "hello", tmp_path)
    assert any('bearer_token_env_var="MCP_HUDDLE_TOKEN"' in a for a in codex_argv)

    monkeypatch.setenv("MCP_HUDDLE_TOKEN", "tok-test-value")
    captured = {}
    monkeypatch.setattr(spawn.subprocess, "Popen", lambda *a, **kw: captured.update(argv=a[0], **kw) or SimpleNamespace(pid=555))
    monkeypatch.setattr(spawn, "_reap_in_background", lambda *a, **kw: None)
    spawn.codex_resume("t1", "hi", str(tmp_path), str(tmp_path / "c.jsonl"), mcp_url="http://127.0.0.1:45303/mcp")
    assert captured["env"]["MCP_HUDDLE_TOKEN"] == "tok-test-value"
    assert any('bearer_token_env_var="MCP_HUDDLE_TOKEN"' in a for a in captured["argv"])
