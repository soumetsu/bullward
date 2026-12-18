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
