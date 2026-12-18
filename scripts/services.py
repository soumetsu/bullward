"""Start and stop durable local Bullward services.

Run from any directory::

    python -m scripts.services start
    python -m scripts.services status
    python -m scripts.services restart --no-live
    python -m scripts.services stop

The launcher resolves the checkout from this file, keeps logs and ownership
metadata in its ignored ``.bullward-local`` directory, and detaches both
servers from the calling terminal/session.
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
        return json.loads(body) == {"status": "ok"}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False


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


_scope_runner: str | None | bool = False  # False = not probed yet.


def _scope_prefix(name: str, port: int) -> list[str]:
    """Run a server in its own transient systemd user scope when one is available (Linux).

    Agent runtimes such as Orca put every child of a chat or terminal into a per-session systemd scope and stop
    that scope when the session ends. A new process session (setsid) does not leave the scope, so the servers
    would die with the agent; a separate user scope survives that teardown. Elsewhere (Windows, macOS, Linux
    without a systemd user manager) the plain detached start is used. Opt out with BULLWARD_SERVICES_SCOPE=0.
    """
    global _scope_runner
    if os.name == "nt" or os.environ.get("BULLWARD_SERVICES_SCOPE") == "0":
        return []
    if _scope_runner is False:
        _scope_runner = None
        runner = _which("systemd-run")
        if runner:
            try:
                probe = subprocess.run([runner, "--user", "--scope", "--quiet", "--collect", "--", "true"],
                                       stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
                if probe.returncode == 0:
                    _scope_runner = runner
            except (OSError, subprocess.SubprocessError):
                pass
    if not _scope_runner:
        return []
    unit = f"bullward-{name}-{port}-{os.getpid()}-{time.time_ns() % 10**9}"
    # --scope executes the command in place, so the recorded pid is the server itself.
    return [_scope_runner, "--user", "--scope", "--quiet", "--collect", f"--unit={unit}", "--"]


def _spawn(name: str, command: list[str], env: dict[str, str], port: int, tokens: list[str],
           cwd: Path = ROOT) -> subprocess.Popen:
    command = _scope_prefix(name, port) + list(command)
    LOCAL.mkdir(parents=True, exist_ok=True)
    _, state_path, log_path = _paths(name)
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
    command = [sys.executable, "-B", "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)]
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
    env = dict(os.environ)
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
    deadline = time.monotonic() + 8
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
        suffix = f", launcher pid {pid}" if owned else ", not launcher-owned"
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
