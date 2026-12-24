import json
from pathlib import Path
from unittest.mock import patch

from scripts import services


def test_health_checks_identify_bullward_not_just_an_open_port():
    with patch.object(services, "_read_url", return_value=(200, b'{"status":"ok"}')):
        assert services._backend_healthy(8011)
    with patch.object(services, "_read_url", return_value=(200, b'{"status":"other"}')):
        assert not services._backend_healthy(8011)
    body = b'<div id="app"></div><script type="module" src="/src/main.js"></script>'
    with patch.object(services, "_read_url", return_value=(200, body)):
        assert services._frontend_healthy(5185)


def test_the_current_health_body_with_its_api_revision_is_healthy():
    """Prompt 87 added `api_revision` to /api/health; the launcher timed out on it during the Merge A restart."""
    from backend.main import API_REVISION
    current = json.dumps({"status": "ok", "api_revision": API_REVISION}).encode()
    with patch.object(services, "_read_url", return_value=(200, current)):
        assert services._backend_healthy(8011)
    for foreign in (b'{"status":"ok","service":"other"}', b'["ok"]', b'"ok"', b'{"api_revision":3}'):
        with patch.object(services, "_read_url", return_value=(200, foreign)):
            assert not services._backend_healthy(8011), foreign


def test_start_preflights_both_ports_before_spawning():
    states = {"backend": "closed", "frontend": "foreign"}
    with patch.object(services, "_classify", side_effect=lambda name, port: states[name]), \
            patch.object(services, "_metadata_issue", return_value=None), \
            patch.object(services, "_spawn") as spawn:
        try:
            services.start(8011, 5185, False)
        except services.ServiceError as error:
            assert "5185" in str(error) and "Nothing was started" in str(error)
        else:
            raise AssertionError("foreign frontend port must block startup")
    spawn.assert_not_called()


def test_stale_dead_pid_metadata_is_reported_removed_and_start_can_continue(tmp_path, capsys):
    old_local = services.LOCAL
    services.LOCAL = tmp_path
    try:
        (tmp_path / "backend.pid").write_text("987654321\n", encoding="ascii")
        (tmp_path / "backend.json").write_text(json.dumps({"command_tokens": ["uvicorn"]}), encoding="utf-8")
        with patch.object(services, "_classify", return_value="healthy"):
            # Healthy services are never duplicated; stale metadata is harmless.
            assert services.start(8011, 5185, False) == 0
        assert "already healthy" in capsys.readouterr().out
    finally:
        services.LOCAL = old_local


def test_owned_process_requires_every_recorded_command_token():
    state = {"command_tokens": ["uvicorn", "backend.main:app", "--port", "8011"]}
    with patch.object(services, "_command_line", return_value="python -m uvicorn backend.main:app --port 8011"):
        assert services._owned("backend", 42, state)
    with patch.object(services, "_command_line", return_value="python unrelated.py --port 8011"):
        assert not services._owned("backend", 42, state)


def test_start_spawns_frontend_in_frontend_dir_and_respects_live_env(monkeypatch):
    monkeypatch.setenv("INVEST_LIVE_FEED", "0")
    calls = []

    def fake_spawn(name, command, env, port, tokens, cwd=services.ROOT):
        calls.append((name, cwd, env["INVEST_LIVE_FEED"], env["INVEST_API_TARGET"]))
        return type("P", (), {"poll": lambda self: None})()

    with patch.object(services, "_classify", return_value="closed"), \
            patch.object(services, "_metadata_issue", return_value=None), \
            patch.object(services, "_backend_command", return_value=(["uvicorn"], ["uvicorn"])), \
            patch.object(services, "_frontend_command", return_value=(["node", "vite"], ["vite"])), \
            patch.object(services, "_spawn", side_effect=fake_spawn), \
            patch.object(services, "_wait_healthy"):
        assert services.main(["start", "--backend-port", "8011", "--frontend-port", "5185"]) == 0
    assert calls == [
        ("backend", services.ROOT, "0", "http://127.0.0.1:8011"),
        ("frontend", services.FRONTEND, "0", "http://127.0.0.1:8011"),
    ]


def test_systemd_probe_runs_once_and_can_be_disabled(monkeypatch):
    # Agent runtimes adopt and kill orphaned chat descendants; servers must run as systemd user services.
    monkeypatch.delenv("BULLWARD_SERVICES_SYSTEMD", raising=False)
    monkeypatch.setattr(services, "_systemd_runner", False)
    monkeypatch.setattr(services.os, "name", "posix")
    monkeypatch.setattr(services, "_which", lambda program: "/usr/bin/" + program)
    probes = []

    def fake_run(argv, **kwargs):
        probes.append(argv)
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(services.subprocess, "run", fake_run)
    assert services._systemd() == "/usr/bin/systemd-run"
    assert services._systemd() == "/usr/bin/systemd-run"
    assert probes == [["/usr/bin/systemd-run", "--user", "--quiet", "--collect", "--wait", "--", "true"]]

    monkeypatch.setenv("BULLWARD_SERVICES_SYSTEMD", "0")
    assert services._systemd() is None


def test_systemd_falls_back_without_a_user_manager(monkeypatch):
    monkeypatch.delenv("BULLWARD_SERVICES_SYSTEMD", raising=False)
    monkeypatch.setattr(services.os, "name", "posix")
    monkeypatch.setattr(services, "_systemd_runner", False)
    monkeypatch.setattr(services, "_which", lambda program: None)
    assert services._systemd() is None
    monkeypatch.setattr(services, "_systemd_runner", False)
    monkeypatch.setattr(services, "_which", lambda program: "/usr/bin/" + program)
    monkeypatch.setattr(services.subprocess, "run", lambda argv, **kwargs: type("R", (), {"returncode": 1})())
    assert services._systemd() is None


def test_spawn_runs_a_transient_service_with_config_env_only(tmp_path, monkeypatch):
    monkeypatch.setattr(services, "LOCAL", tmp_path)
    monkeypatch.setattr(services, "_systemd_runner", "/usr/bin/systemd-run")
    monkeypatch.setattr(services.os, "name", "posix")
    monkeypatch.delenv("BULLWARD_SERVICES_SYSTEMD", raising=False)
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(services.subprocess, "run", fake_run)
    monkeypatch.setattr(services, "_unit_pid", lambda unit: 4242)
    env = {"PATH": "/usr/bin", "PYTHONPATH": "/x", "INVEST_LIVE_FEED": "1", "OPENAI_API_KEY": "sk-secret",
           "HOME": "/home/u", "BULLWARD_LIVE_EXECUTION": "1", "BULLWARD_LIVE_AUTOMATION": "1", "BULLWARD_LIVE_KILL_SWITCH": "1", "SCHWAB_KILL_SWITCH": "1"}
    handle = services._spawn("backend", ["python", "-m", "uvicorn"], env, 8001, ["uvicorn"])
    run = calls[-1]
    assert run[:5] == ["/usr/bin/systemd-run", "--user", "--quiet", "--collect", "--unit=bullward-backend-8001.service"]
    assert "--property=Restart=on-failure" in run and run[-4:] == ["--", "python", "-m", "uvicorn"]
    assert "--setenv=INVEST_LIVE_FEED=1" in run and "--setenv=PYTHONPATH=/x" in run
    assert not any("OPENAI_API_KEY" in part or "sk-secret" in part for part in run)
    assert not any("LIVE_EXECUTION" in part or "LIVE_AUTOMATION" in part for part in run)      # .env only (Prompt 87); a kill switch passes
    assert "--setenv=BULLWARD_LIVE_KILL_SWITCH=1" in run and "--setenv=SCHWAB_KILL_SWITCH=1" in run
    assert handle.unit == "bullward-backend-8001.service" and handle.pid == 4242
    state = json.loads((tmp_path / "backend.json").read_text(encoding="utf-8"))
    assert state["unit"] == "bullward-backend-8001.service" and state["pid"] == 4242
    assert (tmp_path / "backend.pid").read_text(encoding="ascii").strip() == "4242"


def test_the_live_execution_flag_is_in_no_service_environment(monkeypatch):
    """Without systemd the processes get this environment as it is."""
    monkeypatch.setenv("BULLWARD_LIVE_EXECUTION", "1")
    monkeypatch.setenv("BULLWARD_LIVE_AUTOMATION", "1")
    monkeypatch.setenv("BULLWARD_LIVE_KILL_SWITCH", "1")
    env = services._base_env(True, 8001)
    assert not {"BULLWARD_LIVE_EXECUTION", "BULLWARD_LIVE_AUTOMATION"} & env.keys() and env["BULLWARD_LIVE_KILL_SWITCH"] == "1" and "PATH" in env


def test_stop_uses_systemctl_for_a_recorded_unit(tmp_path, monkeypatch):
    monkeypatch.setattr(services, "LOCAL", tmp_path)
    (tmp_path / "frontend.pid").write_text("777\n", encoding="ascii")
    (tmp_path / "frontend.json").write_text(json.dumps(
        {"command_tokens": ["vite"], "unit": "bullward-frontend-5175.service"}), encoding="utf-8")
    monkeypatch.setattr(services, "_unit_pid", lambda unit: 778)  # restarted once: a new main pid
    monkeypatch.setattr(services, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(services, "_command_line", lambda pid: "node vite.js --port 5175")
    stopped = []
    monkeypatch.setattr(services, "_systemctl", lambda *args, **kwargs: stopped.append(args))
    assert services._stop_owned("frontend", quiet=True)
    assert stopped == [("stop", "bullward-frontend-5175.service")]
    assert not (tmp_path / "frontend.json").exists()
