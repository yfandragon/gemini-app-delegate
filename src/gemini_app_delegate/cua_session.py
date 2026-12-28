#!/usr/bin/env python3
"""
Persistent `cua-driver mcp` session manager with window caching and silent Gemini.app wake-up.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import threading
import time
from typing import Any, Dict, Optional, Tuple

from . import __version__
from .cli import CuaClient, DelegateError, GEMINI_APP_BUNDLE

_READ_ONLY_TOOLS = frozenset({"list_windows", "get_window_state", "list_apps", "get_desktop_state"})


class PersistentCuaClient(CuaClient):
    """Thread-safe persistent `cua-driver mcp` stdio client with fallback to `cua-driver call`."""

    def __init__(self, binary: Optional[str] = None, session: Optional[str] = None):
        super().__init__(binary=binary, session=session)
        self._rpc_lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._next_id = 1
        self._mcp_broken = False
        self._window_cache: Optional[Tuple[int, int, Dict[str, Any]]] = None
        self._window_cache_ts: float = 0.0

    def _start_mcp_locked(self) -> subprocess.Popen:
        binary = self._require_binary()
        if self._proc is not None and self._proc.poll() is None:
            return self._proc

        proc = subprocess.Popen(
            [binary, "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self._proc = proc
        try:
            init_resp = self._send_rpc_locked(
                proc,
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "gemini-app-delegate-gappd", "version": __version__},
                },
                timeout=8.0,
            )
            if "error" in init_resp:
                raise DelegateError(
                    f"cua-driver mcp initialize failed: {init_resp['error']}",
                    code="CUA_MCP_INIT_FAILED",
                )
            self._send_notify_locked(proc, "notifications/initialized", {})
            return proc
        except Exception:
            self._terminate_proc_locked()
            raise

    def _terminate_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _send_notify_locked(self, proc: subprocess.Popen, method: str, params: Dict[str, Any]) -> None:
        assert proc.stdin is not None
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def _readline_timeout(self, proc: subprocess.Popen, timeout: float) -> str:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        deadline = time.monotonic() + max(0.5, float(timeout))
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise DelegateError(
                    f"cua-driver mcp timed out after {timeout:.1f}s waiting for response.",
                    code="CUA_MCP_TIMEOUT",
                )
            ready, _, _ = select.select([fd], [], [], min(rem, 1.0))
            if ready:
                line = proc.stdout.readline()
                if not line:
                    raise DelegateError("cua-driver mcp EOF while reading response.", code="CUA_MCP_EOF")
                return line

    def _send_rpc_locked(
        self,
        proc: subprocess.Popen,
        method: str,
        params: Dict[str, Any],
        *,
        timeout: float,
    ) -> Dict[str, Any]:
        assert proc.stdin is not None
        req_id = self._next_id
        self._next_id += 1
        req = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        proc.stdin.flush()

        while True:
            raw = self._readline_timeout(proc, timeout).strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == req_id:
                return msg

    @staticmethod
    def _unwrap_mcp_result(tool: str, resp: Dict[str, Any]) -> Any:
        if "error" in resp and resp["error"]:
            err = resp["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise DelegateError(f"cua-driver mcp {tool} error: {msg}", code="CUA_CALL_FAILED")

        result = resp.get("result")
        if not isinstance(result, dict):
            return result

        if result.get("isError"):
            content = result.get("content") or []
            err_text = ""
            if isinstance(content, list) and content:
                err_text = str((content[0] or {}).get("text") or "")
            raise DelegateError(
                f"cua-driver call {tool} failed: {err_text or json.dumps(result, ensure_ascii=False)[:400]}",
                code="CUA_CALL_FAILED",
                details={"tool": tool, "raw": err_text[:500]},
            )

        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]

        content = result.get("content") or []
        if isinstance(content, list) and content:
            text = str((content[0] or {}).get("text") or "").strip()
            if text:
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return {"raw": text}
        return result

    def call(self, tool: str, args: Optional[Dict[str, Any]] = None, *, timeout: float = 25.0) -> Any:
        payload = dict(args or {})
        payload.setdefault("session", self.session)

        if self._mcp_broken:
            return super().call(tool, payload, timeout=timeout)

        with self._rpc_lock:
            is_readonly = tool in _READ_ONLY_TOOLS
            max_attempts = 2 if is_readonly else 1
            for attempt in range(max_attempts):
                try:
                    proc = self._start_mcp_locked()
                except DelegateError:
                    self._mcp_broken = True
                    return super().call(tool, payload, timeout=timeout)
                except Exception:
                    self._mcp_broken = True
                    return super().call(tool, payload, timeout=timeout)

                try:
                    resp = self._send_rpc_locked(
                        proc,
                        "tools/call",
                        {"name": tool, "arguments": payload},
                        timeout=timeout,
                    )
                    return self._unwrap_mcp_result(tool, resp)
                except (BrokenPipeError, OSError, DelegateError) as exc:
                    if isinstance(exc, DelegateError) and exc.code == "CUA_CALL_FAILED":
                        raise
                    # Transport error or timeout: reset persistent child.
                    self._terminate_proc_locked()
                    if is_readonly and attempt + 1 < max_attempts:
                        continue
                    if isinstance(exc, DelegateError):
                        raise
                    raise DelegateError(
                        f"cua-driver mcp transport failed during {tool}: {exc}",
                        code="CUA_MCP_TRANSPORT_ERROR",
                    )

        return super().call(tool, payload, timeout=timeout)

    def invalidate_window_cache(self) -> None:
        self._window_cache = None
        self._window_cache_ts = 0.0

    def ensure_gemini_running(self, *, wait_sec: float = 15.0) -> Tuple[int, int, Dict[str, Any]]:
        if not GEMINI_APP_BUNDLE.exists():
            raise DelegateError(
                "Gemini.app not found at /Applications/Gemini.app.",
                code="GEMINI_APP_NOT_FOUND",
            )
        # Launch silently in background without stealing focus (-g) or activating (-j).
        subprocess.Popen(
            ["open", "-g", "-j", "-a", str(GEMINI_APP_BUNDLE)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + max(3.0, wait_sec)
        last_err: Optional[DelegateError] = None
        while time.monotonic() < deadline:
            time.sleep(0.5)
            try:
                return super().find_gemini_window()
            except DelegateError as exc:
                last_err = exc
        raise last_err or DelegateError(
            "Launched Gemini.app in background, but its main window did not appear in time.",
            code="GEMINI_WINDOW_NOT_FOUND",
        )

    def find_gemini_window(
        self,
        *,
        force_refresh: bool = False,
        auto_launch: bool = True,
        cache_ttl_sec: float = 300.0,
    ) -> Tuple[int, int, Dict[str, Any]]:
        now = time.monotonic()
        if not force_refresh and self._window_cache is not None and (now - self._window_cache_ts) < cache_ttl_sec:
            return self._window_cache

        try:
            win = super().find_gemini_window()
        except DelegateError as exc:
            if auto_launch and exc.code == "GEMINI_WINDOW_NOT_FOUND":
                win = self.ensure_gemini_running()
            else:
                raise

        self._window_cache = win
        self._window_cache_ts = time.monotonic()
        return win

    def close(self) -> None:
        with self._rpc_lock:
            self._terminate_proc_locked()

    def health_info(self) -> Dict[str, Any]:
        alive = self._proc is not None and self._proc.poll() is None
        return {
            "binary": self.binary,
            "persistent_mcp_alive": alive,
            "mcp_fallback_mode": self._mcp_broken,
            "window_cached": self._window_cache is not None,
            "cached_pid": self._window_cache[0] if self._window_cache else None,
            "cached_window_id": self._window_cache[1] if self._window_cache else None,
        }
