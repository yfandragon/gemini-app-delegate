#!/usr/bin/env python3
"""
macOS LaunchAgent lifecycle management for `gappd` (`com.gemini-app-delegate.gappd`).
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

SERVICE_LABEL = "com.gemini-app-delegate.gappd"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18789


def launch_agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def plist_path() -> Path:
    return launch_agents_dir() / f"{SERVICE_LABEL}.plist"


def logs_dir() -> Path:
    return Path.home() / ".cache" / "gemini-app-delegate" / "logs"


def resolve_service_executable() -> List[str]:
    """Resolve the most reliable invocation command for LaunchAgent ProgramArguments."""
    local_bin = Path.home() / ".local" / "bin" / "gemini-app-delegate"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return [str(local_bin)]
    which_bin = shutil.which("gemini-app-delegate")
    if which_bin:
        return [which_bin]
    return [sys.executable, "-m", "gemini_app_delegate.cli"]


def build_launchd_plist(
    program_args: List[str],
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    auto_launch: bool = True,
    home_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    home = str((home_dir or Path.home()).resolve())
    log_root = (home_dir or Path.home()).resolve() / ".cache" / "gemini-app-delegate" / "logs"
    serve_args = list(program_args) + ["serve", "--host", host, "--port", str(int(port))]
    if not auto_launch:
        serve_args.append("--no-auto-launch")

    explicit_path = ":".join(
        [
            "/opt/homebrew/bin",
            "/usr/local/bin",
            f"{home}/.local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
    )

    return {
        "Label": SERVICE_LABEL,
        "ProgramArguments": serve_args,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        "WorkingDirectory": home,
        "EnvironmentVariables": {
            "HOME": home,
            "PATH": explicit_path,
            "PYTHONUNBUFFERED": "1",
        },
        "StandardOutPath": str(log_root / "gappd.log"),
        "StandardErrorPath": str(log_root / "gappd.err.log"),
    }


def _launchctl(args: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=10)


def _uid_domain() -> str:
    return f"gui/{os.getuid()}"


def probe_daemon_health(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, timeout: float = 1.5) -> Optional[Dict[str, Any]]:
    url = f"http://{host}:{int(port)}/health"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return None
    return None


def install_service(*, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, auto_launch: bool = True) -> Dict[str, Any]:
    target = plist_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    log_root = logs_dir()
    log_root.mkdir(parents=True, exist_ok=True)

    prog = resolve_service_executable()
    plist_obj = build_launchd_plist(prog, host=host, port=port, auto_launch=auto_launch)
    with target.open("wb") as fh:
        plistlib.dump(plist_obj, fh, sort_keys=False)

    domain = _uid_domain()
    service_target = f"{domain}/{SERVICE_LABEL}"
    # Unload any stale registration cleanly and wait for launchd teardown before bootstrapping.
    bootout = _launchctl(["bootout", service_target])
    if bootout.returncode == 0:
        import time

        teardown_deadline = time.monotonic() + 3.0
        while time.monotonic() < teardown_deadline:
            if _launchctl(["print", service_target]).returncode != 0:
                break
            time.sleep(0.1)

    boot = _launchctl(["bootstrap", domain, str(target)])
    if boot.returncode != 0:
        # Fallback for older launchctl semantics
        load = _launchctl(["load", "-w", str(target)])
        if load.returncode != 0:
            return {
                "ok": False,
                "plist_path": str(target),
                "error": (boot.stderr or load.stderr or boot.stdout).strip(),
            }
    _launchctl(["kickstart", "-k", service_target])

    import time

    health = None
    health_deadline = time.monotonic() + 3.0
    while time.monotonic() < health_deadline:
        health = probe_daemon_health(host=host, port=port, timeout=0.6)
        if health and health.get("ok"):
            break
        time.sleep(0.15)

    return {
        "ok": True,
        "label": SERVICE_LABEL,
        "plist_path": str(target),
        "program_arguments": plist_obj["ProgramArguments"],
        "stdout_log": plist_obj["StandardOutPath"],
        "stderr_log": plist_obj["StandardErrorPath"],
        "health": health,
    }


def uninstall_service() -> Dict[str, Any]:
    target = plist_path()
    domain = _uid_domain()
    service_target = f"{domain}/{SERVICE_LABEL}"
    bootout = _launchctl(["bootout", service_target])
    if bootout.returncode != 0 and target.exists():
        _launchctl(["unload", "-w", str(target)])
    existed = target.exists()
    if existed:
        target.unlink()
    return {
        "ok": True,
        "label": SERVICE_LABEL,
        "removed_plist": existed,
        "plist_path": str(target),
    }


def service_status(*, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> Dict[str, Any]:
    target = plist_path()
    domain = _uid_domain()
    service_target = f"{domain}/{SERVICE_LABEL}"
    proc = _launchctl(["print", service_target])
    loaded = proc.returncode == 0
    health = probe_daemon_health(host=host, port=port, timeout=1.5)
    return {
        "label": SERVICE_LABEL,
        "plist_installed": target.exists(),
        "plist_path": str(target),
        "launchd_loaded": loaded,
        "daemon_healthy": bool(health and health.get("ok")),
        "health": health,
        "logs_dir": str(logs_dir()),
    }


def service_logs(*, lines: int = 60) -> Dict[str, Any]:
    log_root = logs_dir()
    out_file = log_root / "gappd.log"
    err_file = log_root / "gappd.err.log"

    def _tail(p: Path) -> str:
        if not p.exists():
            return ""
        content = p.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(content[-max(1, int(lines)) :])

    return {
        "stdout_path": str(out_file),
        "stderr_path": str(err_file),
        "stdout_tail": _tail(out_file),
        "stderr_tail": _tail(err_file),
    }
