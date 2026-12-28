#!/usr/bin/env python3
"""
Ultra-fast thin CLI (`gapp`) for macOS Gemini.app via `gappd`.
Supports direct questions, Unix stdin pipes, streaming terminal output, interactive REPL,
and LaunchAgent service management.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import __version__
from .service import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    install_service,
    probe_daemon_health,
    resolve_service_executable,
    service_logs,
    service_status,
    uninstall_service,
)

SUBCOMMANDS = frozenset({"chat", "serve", "status", "stop", "sessions", "doctor", "service"})


def compose_piped_prompt(prompt_args: List[str], stdin_text: str) -> str:
    prompt = " ".join(prompt_args).strip()
    piped = (stdin_text or "").strip()
    if piped and prompt:
        return f"[Piped Input]\n```\n{piped}\n```\n\n{prompt}"
    if piped:
        return piped
    return prompt


def ensure_daemon_running(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, wait_sec: float = 5.0) -> Dict[str, Any]:
    health = probe_daemon_health(host=host, port=port, timeout=1.0)
    if health and health.get("ok"):
        return health

    cmd = resolve_service_executable() + ["serve", "--host", host, "--port", str(int(port))]
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + max(1.0, wait_sec)
    while time.monotonic() < deadline:
        time.sleep(0.12)
        health = probe_daemon_health(host=host, port=port, timeout=0.8)
        if health and health.get("ok"):
            return health
    raise RuntimeError(f"Failed to start gappd on http://{host}:{port}")


def _auth_headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    api_key = os.environ.get("GAPP_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _http_get_json(host: str, port: int, path: str, timeout: float = 10.0) -> Tuple[int, Any]:
    conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
    try:
        conn.request("GET", path, headers=_auth_headers())
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(raw) if raw else {}
    finally:
        conn.close()


def _http_post_json(host: str, port: int, path: str, payload: Dict[str, Any], timeout: float = 180.0) -> Tuple[int, Any]:
    conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
    try:
        conn.request("POST", path, body=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=_auth_headers())
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(raw) if raw else {}
    finally:
        conn.close()


def _stream_delegate(
    host: str,
    port: int,
    payload: Dict[str, Any],
    *,
    timeout: float = 180.0,
    emit_json: bool = False,
) -> int:
    conn = http.client.HTTPConnection(host, int(port), timeout=timeout + 10.0)
    printed_any = False
    try:
        req_payload = dict(payload)
        req_payload["stream"] = True
        conn.request(
            "POST",
            "/v1/delegate",
            body=json.dumps(req_payload, ensure_ascii=False).encode("utf-8"),
            headers=_auth_headers(),
        )
        resp = conn.getresponse()
        if resp.status >= 400:
            raw = resp.read().decode("utf-8", errors="replace")
            print(raw, file=sys.stderr)
            return 1

        while True:
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            ev = json.loads(line)
            etype = ev.get("type")
            if etype == "delta":
                txt = ev.get("text") or ""
                if txt and not emit_json:
                    sys.stdout.write(txt)
                    sys.stdout.flush()
                    printed_any = True
            elif etype == "done":
                if emit_json:
                    print(json.dumps(ev.get("meta") or ev, ensure_ascii=False, indent=2))
                else:
                    if not printed_any and ev.get("text"):
                        sys.stdout.write(ev["text"])
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                return 0
            elif etype == "error":
                if emit_json:
                    print(json.dumps(ev, ensure_ascii=False, indent=2), file=sys.stderr)
                else:
                    print(f"\n[{ev.get('code', 'ERROR')}] {ev.get('message', '')}", file=sys.stderr)
                return 1
        if printed_any and not emit_json:
            sys.stdout.write("\n")
            sys.stdout.flush()
        return 0
    except KeyboardInterrupt:
        print("\n[Cancelled]", file=sys.stderr)
        return 130
    finally:
        conn.close()


def build_prompt_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gapp",
        description="Fast local CLI for macOS Gemini.app via gappd (streaming, session-bound, zero host LLM).",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("-s", "--session", help="Session key to preserve multi-turn memory.")
    p.add_argument("-c", "--context", action="append", default=[], help="Local file or directory to pack as context.")
    p.add_argument("-m", "--model", help="Virtual model tier (`current`, `fast`, `deep`) or explicit model name.")
    p.add_argument("--new", action="store_true", help="Start a brand-new conversation in Gemini.app.")
    p.add_argument("--no-stream", action="store_true", help="Wait for complete reply instead of streaming.")
    p.add_argument("--no-incremental", action="store_true", help="Send full context snapshot instead of incremental diff.")
    p.add_argument("--max-context-bytes", type=int, default=120_000, help="Context byte budget (default: 120000).")
    p.add_argument("--timeout", type=float, default=180.0, help="Timeout in seconds (default: 180).")
    p.add_argument("--host", default=DEFAULT_HOST)
    p.add_argument("--port", type=int, default=int(os.environ.get("GAPP_PORT", DEFAULT_PORT)))
    p.add_argument("--json", action="store_true", help="Output structured JSON metadata.")
    p.add_argument("prompt", nargs="*", help="Prompt text (also supports piped stdin).")
    return p


def _run_repl(args: argparse.Namespace) -> int:
    ensure_daemon_running(args.host, args.port)
    session_key = args.session or f"gapp-repl:{os.getpid()}"
    print(f"gapp interactive chat (session={session_key}, model={args.model or 'current'}). Type /exit to quit, /new for new chat.")
    first_turn = bool(args.new)
    while True:
        try:
            line = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line in ("/exit", "/quit", "exit", "quit"):
            return 0
        if line == "/new":
            first_turn = True
            print("[Next message will start a fresh Gemini.app conversation]")
            continue

        sys.stdout.write("gemini> ")
        sys.stdout.flush()
        payload = {
            "prompt": line,
            "session_key": session_key,
            "new_chat": first_turn,
            "model": args.model,
            "caller": "gapp-repl",
            "timeout_sec": args.timeout,
        }
        rc = _stream_delegate(args.host, args.port, payload, timeout=args.timeout, emit_json=False)
        first_turn = False
        if rc != 0:
            print("[Turn failed; you can retry or /new]", file=sys.stderr)


def _run_subcommand(cmd: str, rest: List[str]) -> int:
    default_port = int(os.environ.get("GAPP_PORT", DEFAULT_PORT))

    if cmd == "serve":
        p = argparse.ArgumentParser(prog="gapp serve")
        p.add_argument("--host", default=DEFAULT_HOST)
        p.add_argument("--port", type=int, default=default_port)
        p.add_argument("--no-auto-launch", action="store_true")
        a = p.parse_args(rest)
        from .daemon import run_daemon_server

        return run_daemon_server(host=a.host, port=a.port, auto_launch=not a.no_auto_launch)

    if cmd == "chat":
        p = argparse.ArgumentParser(prog="gapp chat")
        p.add_argument("-s", "--session", help="Session key")
        p.add_argument("-m", "--model", help="Model tier (`current`, `fast`, `deep`)")
        p.add_argument("--new", action="store_true")
        p.add_argument("--timeout", type=float, default=180.0)
        p.add_argument("--host", default=DEFAULT_HOST)
        p.add_argument("--port", type=int, default=default_port)
        a = p.parse_args(rest)
        return _run_repl(a)

    if cmd == "status":
        p = argparse.ArgumentParser(prog="gapp status")
        p.add_argument("--host", default=DEFAULT_HOST)
        p.add_argument("--port", type=int, default=default_port)
        a = p.parse_args(rest)
        health = probe_daemon_health(a.host, a.port, timeout=1.5)
        out = {"running": bool(health and health.get("ok")), "host": a.host, "port": a.port, "health": health}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out["running"] else 1

    if cmd == "stop":
        p = argparse.ArgumentParser(prog="gapp stop")
        p.add_argument("--host", default=DEFAULT_HOST)
        p.add_argument("--port", type=int, default=default_port)
        a = p.parse_args(rest)
        if not probe_daemon_health(a.host, a.port, timeout=1.0):
            print(json.dumps({"ok": True, "already_stopped": True}))
            return 0
        status, data = _http_post_json(a.host, a.port, "/v1/shutdown", {}, timeout=5.0)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0 if status == 200 else 1

    if cmd == "sessions":
        p = argparse.ArgumentParser(prog="gapp sessions")
        p.add_argument("--host", default=DEFAULT_HOST)
        p.add_argument("--port", type=int, default=default_port)
        a = p.parse_args(rest)
        if probe_daemon_health(a.host, a.port, timeout=1.0):
            _, data = _http_get_json(a.host, a.port, "/v1/sessions")
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        from .cli import list_session_bindings

        print(json.dumps(list_session_bindings(), ensure_ascii=False, indent=2))
        return 0

    if cmd == "doctor":
        p = argparse.ArgumentParser(prog="gapp doctor")
        p.add_argument("--host", default=DEFAULT_HOST)
        p.add_argument("--port", type=int, default=default_port)
        a = p.parse_args(rest)
        if probe_daemon_health(a.host, a.port, timeout=1.0):
            _, data = _http_get_json(a.host, a.port, "/v1/doctor", timeout=20.0)
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0 if data.get("ok") else 1
        from .cli import CuaClient, run_doctor

        res = run_doctor(CuaClient())
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if cmd == "service":
        p = argparse.ArgumentParser(prog="gapp service")
        sub = p.add_subparsers(dest="action", required=True)
        p_in = sub.add_parser("install")
        p_in.add_argument("--host", default=DEFAULT_HOST)
        p_in.add_argument("--port", type=int, default=default_port)
        p_in.add_argument("--no-auto-launch", action="store_true")
        sub.add_parser("uninstall")
        p_st = sub.add_parser("status")
        p_st.add_argument("--host", default=DEFAULT_HOST)
        p_st.add_argument("--port", type=int, default=default_port)
        p_lg = sub.add_parser("logs")
        p_lg.add_argument("-n", "--lines", type=int, default=60)
        a = p.parse_args(rest)

        if a.action == "install":
            res = install_service(host=a.host, port=a.port, auto_launch=not a.no_auto_launch)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        if a.action == "uninstall":
            res = uninstall_service()
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if a.action == "status":
            res = service_status(host=a.host, port=a.port)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if a.action == "logs":
            res = service_logs(lines=a.lines)
            if res["stdout_tail"]:
                print("=== stdout ===\n" + res["stdout_tail"])
            if res["stderr_tail"]:
                print("=== stderr ===\n" + res["stderr_tail"])
            if not res["stdout_tail"] and not res["stderr_tail"]:
                print(f"No logs yet under {Path(res['stdout_path']).parent}")
            return 0

    return 2


def main(argv: Optional[List[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] in SUBCOMMANDS:
        return _run_subcommand(raw_argv[0], raw_argv[1:])

    parser = build_prompt_parser()
    args = parser.parse_args(raw_argv)

    stdin_text = ""
    if not sys.stdin.isatty():
        stdin_text = sys.stdin.read()

    final_prompt = compose_piped_prompt(args.prompt, stdin_text)
    if not final_prompt:
        parser.print_help()
        return 2

    try:
        ensure_daemon_running(args.host, args.port)
    except Exception as exc:
        print(json.dumps({"ok": False, "code": "DAEMON_START_FAILED", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    payload = {
        "prompt": final_prompt,
        "session_key": args.session,
        "new_chat": bool(args.new),
        "context_paths": [str(Path(p).expanduser().resolve()) for p in args.context],
        "max_context_bytes": int(args.max_context_bytes),
        "incremental_context": not bool(args.no_incremental),
        "model": args.model,
        "caller": "gapp",
        "timeout_sec": float(args.timeout),
    }

    if args.no_stream:
        status, data = _http_post_json(args.host, args.port, "/v1/delegate", payload, timeout=args.timeout + 15.0)
        if status >= 400:
            print(json.dumps(data, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(data.get("content") or "")
        return 0

    return _stream_delegate(args.host, args.port, payload, timeout=args.timeout, emit_json=bool(args.json))


if __name__ == "__main__":
    sys.exit(main())
