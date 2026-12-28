"""Start and stop durable local Bullward services.

Run from any directory::

    python -m scripts.services start
    python -m scripts.services status
    python -m scripts.services restart --no-live
    python -m scripts.services stop

The launcher resolves the checkout from this file, keeps logs and ownership
metadata in its ignored ``.bullward-local`` directory, and detaches both
servers from the calling terminal/session.

On Linux with a systemd user manager each server runs as a transient user
service (``bullward-backend-8001.service``, ``bullward-frontend-5175.service``).
systemd itself is then the parent process, so agent runtimes that adopt and
kill every orphaned descendant of a chat (Orca's ``orca-provider-exec`` is a
child subreaper) cannot take the servers down, and a crashed server restarts on
its own. Inspect them with ``systemctl --user status bullward-backend-8001``.
Elsewhere, or with ``BULLWARD_SERVICES_SYSTEMD=0``, both run as detached
processes in their own session.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / ".bullward-local"
FRONTEND = ROOT / "frontend"
SERVICE_NAMES = ("backend", "frontend")


class ServiceError(RuntimeError):
    pass


def _paths(name: str) -> tuple[Path, Path, Path]:
    return LOCAL / f"{name}.pid", LOCAL / f"{name}.json", LOCAL / f"{name}.log"


def _read_url(url: str, timeout: float = 1.0) -> tuple[int | None, bytes]:
    try:
        with urlopen(url, timeout=timeout) as response:
            return response.status, response.read(128 * 1024)
    except HTTPError as error:
        return error.code, error.read(128 * 1024)
    except (OSError, URLError):
        return None, b""


def _backend_healthy(port: int) -> bool:
    status, body = _read_url(f"http://127.0.0.1:{port}/api/health")
    if status != 200:
        return False
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    # Prompt 87: the body also names the API revision so a stale browser tab can tell; nothing else is a Bullward body.
    return isinstance(payload, dict) and payload.get("status") == "ok" and set(payload) <= {"status", "api_revision"}


def _frontend_healthy(port: int) -> bool:
    status, body = _read_url(f"http://127.0.0.1:{port}/")
    return status == 200 and b'<div id="app"></div>' in body and b'/src/main.js' in body


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            return True
    except OSError:
        return False


def _read_pid(name: str) -> int | None:
    unit = _read_state(name).get("unit")
    if isinstance(unit, str) and unit.startswith("bullward-") and unit.endswith(".service"):
        current = _unit_pid(unit)
        if current is not None:
            return current
    pid_path, _, _ = _paths(name)
    try:
        pid = int(pid_path.read_text(encoding="ascii").strip())
        return pid if pid > 0 else None
    except (OSError, ValueError):
        return None


def _read_state(name: str) -> dict[str, Any]:
    _, state_path, _ = _paths(name)
    try:
        value = json.loads(state_path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _pid_alive(pid: int) -> bool:
    if os.name == "posix":
        try:
            fields = (Path("/proc") / str(pid) / "stat").read_text(encoding="ascii").split()
            if len(fields) > 2 and fields[2] == "Z":
                return False
        except OSError:
            pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _command_line(pid: int) -> str | None:
    """Return a process command line without adding a runtime dependency."""
    if os.name == "posix":
        try:
            return (Path("/proc") / str(pid) / "cmdline").read_bytes().replace(b"\0", b" ").decode(
                "utf-8", "replace"
            )
        except OSError:
            try:
                result = subprocess.run(
                    ["ps", "-p", str(pid), "-o", "command="],
                    check=False, capture_output=True, text=True, timeout=3,
                )
                return result.stdout.strip() if result.returncode == 0 else None
            except (OSError, subprocess.SubprocessError):
                return None
    try:
        result = subprocess.run(
            ["wmic", "process", "where", f"ProcessId={pid}", "get", "CommandLine", "/value"],
            check=False, capture_output=True, text=True, timeout=5,
        )
        for line in result.stdout.splitlines():
            if line.startswith("CommandLine="):
                return line.partition("=")[2]
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _owned(name: str, pid: int, state: dict[str, Any]) -> bool:
    command = _command_line(pid)
    if not command:
        return False
    expected = state.get("command_tokens")
    if not isinstance(expected, list) or not expected:
        return False
    command_lower = command.lower()
    return all(isinstance(token, str) and token.lower() in command_lower for token in expected)


def _remove_metadata(name: str) -> None:
    for path in _paths(name)[:2]:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _metadata_issue(name: str) -> str | None:
    pid_path, state_path, _ = _paths(name)
    if not pid_path.exists() and not state_path.exists():
        return None
    pid = _read_pid(name)
    if pid is None:
        return f"stale or invalid launcher metadata exists for {name}"
    if not _pid_alive(pid):
        return f"stale launcher pid {pid} exists for {name}"
    if not _owned(name, pid, _read_state(name)):
        return f"pid {pid} from {name} metadata no longer matches the launcher command"
    return None


def _classify(name: str, port: int) -> str:
    healthy = _backend_healthy(port) if name == "backend" else _frontend_healthy(port)
    if healthy:
        return "healthy"
    if _port_open(port):
        return "foreign"
    return "closed"


def _wait_healthy(name: str, port: int, process: subprocess.Popen, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise ServiceError(f"{name} exited with status {process.returncode}; see {_paths(name)[2]}")
        if _classify(name, port) == "healthy":
            return
        time.sleep(0.2)
    raise ServiceError(f"timed out waiting for {name} on 127.0.0.1:{port}; see {_paths(name)[2]}")


_systemd_runner: str | None | bool = False  # False = not probed yet.
# Environment passed into a systemd service (it does not inherit the caller's environment). Only configuration:
# API keys stay in the git-ignored .env that the backend reads itself, never in unit properties.
PASS_ENV_PREFIXES = ("INVEST_", "BULLWARD_", "VITE_", "WEBULL_OPENAPI_")
PASS_ENV_NAMES = ("PATH", "PYTHONPATH", "LANG", "LC_ALL", "TZ", "NODE_OPTIONS", "SCHWAB_KILL_SWITCH")
# LIVE execution is switched on in .env only; the backend ignores a process variable as well. A kill switch does pass.
NEVER_PASS_ENV = ("BULLWARD_LIVE_EXECUTION", "BULLWARD_LIVE_AUTOMATION")


def _systemd() -> str | None:
    """The systemd-run path when transient user services work (Linux with a user manager), else None.

    Agent runtimes such as Orca run each chat under a process that is a child subreaper: every orphaned descendant
    (setsid or not, separate scope or not) is re-parented to it and killed when the chat session ends. A transient
    user service is started by the systemd user manager itself, so it is outside that process tree and survives.
    Opt out with BULLWARD_SERVICES_SYSTEMD=0.
    """
    global _systemd_runner
    if os.name == "nt" or os.environ.get("BULLWARD_SERVICES_SYSTEMD") == "0":
        return None
    if _systemd_runner is False:
        _systemd_runner = None
        runner = _which("systemd-run")
        if runner and _which("systemctl"):
            try:
                probe = subprocess.run([runner, "--user", "--quiet", "--collect", "--wait", "--", "true"],
                                       stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
                if probe.returncode == 0:
                    _systemd_runner = runner
            except (OSError, subprocess.SubprocessError):
                pass
    return _systemd_runner or None


def _unit_name(name: str, port: int) -> str:
    return f"bullward-{name}-{port}.service"


def _systemctl(*args: str, timeout: float = 15) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=timeout, check=False)


def _unit_show(unit: str, prop: str) -> str:
    try:
        result = _systemctl("show", "-p", prop, "--value", unit)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _unit_pid(unit: str) -> int | None:
    value = _unit_show(unit, "MainPID")
    return int(value) if value.isdigit() and int(value) > 0 else None


class _Unit:
    """Popen-like handle for a transient service: poll() is None while the unit is (re)starting or running."""

    def __init__(self, unit: str, pid: int | None):
        self.unit, self.pid, self.returncode = unit, pid, None

    def poll(self):
        state = _unit_show(self.unit, "ActiveState")
        if state in ("active", "activating", "reloading"):
            return None
        self.returncode = 1
        return self.returncode


def _service_env(env: dict[str, str]) -> list[str]:
    return [f"--setenv={key}={value}" for key, value in sorted(env.items())
            if key not in NEVER_PASS_ENV and (key in PASS_ENV_NAMES or key.startswith(PASS_ENV_PREFIXES))]


def _spawn_unit(runner: str, name: str, command: list[str], env: dict[str, str], port: int, tokens: list[str],
                cwd: Path, log_path: Path) -> _Unit:
    unit = _unit_name(name, port)
    try:
        _systemctl("reset-failed", unit)  # a failed leftover with this name would block the new unit
    except (OSError, subprocess.SubprocessError):
        pass
    argv = [runner, "--user", "--quiet", "--collect", f"--unit={unit}",
            f"--description=Bullward {name} on 127.0.0.1:{port}", f"--working-directory={cwd}",
            f"--property=StandardOutput=append:{log_path}", f"--property=StandardError=append:{log_path}",
            "--property=Restart=on-failure", "--property=RestartSec=2",
            "--property=StartLimitIntervalSec=60", "--property=StartLimitBurst=4",
            "--property=TimeoutStopSec=60", *_service_env(env), "--", *command]
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise ServiceError(f"systemd could not start {unit}: {detail[-1] if detail else result.returncode}")
    pid = None
    deadline = time.monotonic() + 5
    while pid is None and time.monotonic() < deadline:
        pid = _unit_pid(unit)
        if pid is None:
            time.sleep(0.1)
    if pid is None:
        raise ServiceError(f"{unit} did not report a main pid; see {log_path} or journalctl --user -u {unit}")
    pid_path, state_path, _ = _paths(name)
    pid_path.write_text(f"{pid}\n", encoding="ascii")
    state_path.write_text(json.dumps({
        "pid": pid, "port": port, "command_tokens": tokens, "started_at": time.time(), "root": str(ROOT),
        "unit": unit,
    }, indent=2) + "\n", encoding="utf-8")
    return _Unit(unit, pid)


def _spawn(name: str, command: list[str], env: dict[str, str], port: int, tokens: list[str],
           cwd: Path = ROOT) -> "subprocess.Popen | _Unit":
    LOCAL.mkdir(parents=True, exist_ok=True)
    _, state_path, log_path = _paths(name)
    runner = _systemd()
    if runner:
        return _spawn_unit(runner, name, list(command), env, port, tokens, cwd, log_path)
    log = log_path.open("ab", buffering=0)
    options: dict[str, Any] = {
        "cwd": cwd,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": log,
        "stderr": subprocess.STDOUT,
        "close_fds": True,
    }
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        options["start_new_session"] = True
    try:
        process = subprocess.Popen(command, **options)
    except Exception:
        log.close()
        raise
    log.close()
    pid_path, _, _ = _paths(name)
    pid_path.write_text(f"{process.pid}\n", encoding="ascii")
    state_path.write_text(json.dumps({
        "pid": process.pid,
        "port": port,
        "command_tokens": tokens,
        "started_at": time.time(),
        "root": str(ROOT),
    }, indent=2) + "\n", encoding="utf-8")
    return process


def _backend_command(port: int) -> tuple[list[str], list[str]]:
    command = [sys.executable, "-B", "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port),
               "--timeout-graceful-shutdown", "10"]
    return command, ["uvicorn", "backend.main:app", "--port", str(port)]


def _frontend_command(port: int) -> tuple[list[str], list[str]]:
    node = os.environ.get("NODE") or _which("node")
    vite = FRONTEND / "node_modules" / "vite" / "bin" / "vite.js"
    if not node:
        raise ServiceError("Node.js was not found on PATH. Install the checkout's frontend toolchain first.")
    if not vite.is_file():
        raise ServiceError(f"Vite is missing at {vite.relative_to(ROOT)}. Run the approved frontend install first.")
    command = [node, str(vite), "--host", "127.0.0.1", "--port", str(port), "--strictPort"]
    return command, ["vite", "--port", str(port)]


def _which(program: str) -> str | None:
    from shutil import which
    return which(program)


def _base_env(live: bool, backend_port: int) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if name not in NEVER_PASS_ENV}
    packages = ROOT / ".bullward-local" / "python"
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(packages) + (os.pathsep + existing if existing else "")
    env["INVEST_LIVE_FEED"] = "1" if live else "0"
    env["INVEST_API_TARGET"] = f"http://127.0.0.1:{backend_port}"
    return env


def start(backend_port: int, frontend_port: int, live: bool) -> int:
    if backend_port == frontend_port:
        raise ServiceError("backend and frontend ports must differ")
    states = {name: _classify(name, port) for name, port in (
        ("backend", backend_port), ("frontend", frontend_port)
    )}
    problems = []
    for name, port in (("backend", backend_port), ("frontend", frontend_port)):
        if states[name] == "foreign":
            problems.append(f"127.0.0.1:{port} is already held by something other than a healthy Bullward {name}")
        issue = _metadata_issue(name)
        if issue and states[name] != "healthy":
            pid = _read_pid(name)
            if pid and _pid_alive(pid):
                problems.append(issue)
            else:
                print(f"Removing {issue}.")
                _remove_metadata(name)
    if problems:
        raise ServiceError("; ".join(problems) + ". Nothing was started.")

    env = _base_env(live, backend_port)
    started: list[str] = []
    processes: dict[str, subprocess.Popen] = {}
    try:
        if states["backend"] == "healthy":
            print(f"Backend already healthy at http://127.0.0.1:{backend_port}/api/health")
        else:
            command, tokens = _backend_command(backend_port)
            processes["backend"] = _spawn("backend", command, env, backend_port, tokens)
            started.append("backend")
            _wait_healthy("backend", backend_port, processes["backend"])
            print(f"Backend started at http://127.0.0.1:{backend_port}")

        if states["frontend"] == "healthy":
            print(f"Frontend already healthy at http://127.0.0.1:{frontend_port}/")
        else:
            command, tokens = _frontend_command(frontend_port)
            processes["frontend"] = _spawn("frontend", command, env, frontend_port, tokens, cwd=FRONTEND)
            started.append("frontend")
            _wait_healthy("frontend", frontend_port, processes["frontend"])
            print(f"Frontend started at http://127.0.0.1:{frontend_port}/")
    except Exception:
        for name in reversed(started):
            _stop_owned(name, quiet=True)
        raise
    print(f"Open http://127.0.0.1:{frontend_port}/?source=automation")
    return 0


def _stop_owned(name: str, quiet: bool = False) -> bool:
    pid = _read_pid(name)
    state = _read_state(name)
    if pid is None:
        if not quiet:
            print(f"{name.capitalize()}: no launcher pid file; left untouched.")
        return False
    if not _pid_alive(pid):
        if not quiet:
            print(f"{name.capitalize()}: removed stale pid {pid}.")
        _remove_metadata(name)
        return False
    if not _owned(name, pid, state):
        raise ServiceError(f"Refusing to stop pid {pid}: its command line no longer matches launcher-owned {name}.")
    unit = state.get("unit")
    if isinstance(unit, str) and unit.startswith("bullward-") and unit.endswith(".service"):
        try:
            _systemctl("stop", unit, timeout=65)
        except (OSError, subprocess.SubprocessError) as error:
            raise ServiceError(f"Could not stop {unit}: {error}") from None
        _remove_metadata(name)
        if not quiet:
            print(f"{name.capitalize()}: stopped {unit} (pid {pid}).")
        return True
    try:
        if os.name == "posix":
            group = os.getpgid(pid)
            if group != pid:
                raise ServiceError(f"Refusing to signal unexpected process group {group} for {name} pid {pid}.")
            os.killpg(group, signal.SIGTERM)
        else:
            os.kill(pid, signal.CTRL_BREAK_EVENT)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 65
    while _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    if _pid_alive(pid):
        if os.name == "posix":
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGTERM)
    _remove_metadata(name)
    if not quiet:
        print(f"{name.capitalize()}: stopped launcher-owned pid {pid}.")
    return True


def stop() -> int:
    errors = []
    for name in reversed(SERVICE_NAMES):
        try:
            _stop_owned(name)
        except ServiceError as error:
            errors.append(str(error))
    if errors:
        raise ServiceError(" ".join(errors))
    return 0


def status(backend_port: int, frontend_port: int) -> int:
    exit_code = 0
    for name, port in (("backend", backend_port), ("frontend", frontend_port)):
        state = _classify(name, port)
        pid = _read_pid(name)
        owned = bool(pid and _pid_alive(pid) and _owned(name, pid, _read_state(name)))
        unit = _read_state(name).get("unit") if owned else None
        suffix = (f", launcher pid {pid}" + (f" ({unit})" if unit else "")) if owned else ", not launcher-owned"
        print(f"{name.capitalize()}: {state} on 127.0.0.1:{port}{suffix}")
        if state != "healthy":
            exit_code = 1
    return exit_code


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    result.add_argument("action", choices=("start", "stop", "restart", "status"))
    result.add_argument("--backend-port", type=int, default=8001)
    result.add_argument("--frontend-port", type=int, default=5175)
    result.add_argument("--live", action=argparse.BooleanOptionalAction, default=None,
                        help="enable/disable backend market polling (default: INVEST_LIVE_FEED or enabled)")
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if not (1 <= args.backend_port <= 65535 and 1 <= args.frontend_port <= 65535):
        parser().error("ports must be between 1 and 65535")
    live = (os.environ.get("INVEST_LIVE_FEED", "1") != "0") if args.live is None else args.live
    try:
        if args.action == "start":
            return start(args.backend_port, args.frontend_port, live)
        if args.action == "stop":
            return stop()
        if args.action == "status":
            return status(args.backend_port, args.frontend_port)
        stop()
        return start(args.backend_port, args.frontend_port, live)
    except ServiceError as error:
        print(f"Service error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
