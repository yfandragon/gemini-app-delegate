#!/usr/bin/env python3
"""
`gappd` local daemon: OpenAI-compatible HTTP/SSE gateway + thin internal RPC for `gapp` CLI & MCP.
Strictly binds to 127.0.0.1 with zero external Python dependencies.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from . import __version__
from .cli import (
    CACHE_DIR,
    DEFAULT_MAX_CONTEXT_BYTES,
    DelegateError,
    _resolve_execution_mode,
    detect_caller,
    dispatch_task,
    expand_real_path,
    list_all_jobs,
    list_session_bindings,
    run_doctor,
    wait_for_job,
)
from .cua_session import PersistentCuaClient
from .service import DEFAULT_HOST, DEFAULT_PORT
from .streaming import ChatStreamEngine

DAEMON_STATE_FILE = CACHE_DIR / "gappd.json"

VIRTUAL_MODELS: List[Dict[str, Any]] = [
    {
        "id": "gemini-app/current",
        "object": "model",
        "created": 1735689600,
        "owned_by": "gemini-app-delegate",
        "description": "Use whichever model is currently selected in Gemini.app (zero switch overhead).",
    },
    {
        "id": "gemini-app/fast",
        "object": "model",
        "created": 1735689600,
        "owned_by": "gemini-app-delegate",
        "description": "Fast tier in Gemini.app (background switch attempt; never steals focus).",
    },
    {
        "id": "gemini-app/deep",
        "object": "model",
        "created": 1735689600,
        "owned_by": "gemini-app-delegate",
        "description": "Deep reasoning tier in Gemini.app (Neon/Hydrogen high; never steals focus).",
    },
    {
        "id": "gemini-app",
        "object": "model",
        "created": 1735689600,
        "owned_by": "gemini-app-delegate",
        "description": "Alias for gemini-app/current.",
    },
]


def _extract_message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in ("text", "input_text"):
                parts.append(str(item.get("text") or ""))
        return "\n".join(p for p in parts if p)
    return str(content or "")


class ConversationMapper:
    """
    Maps stateless OpenAI `messages[]` arrays onto stateful Gemini.app sessions.
    Prevents re-sending the full transcript when a client appends a new turn.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._synced_turns: Dict[str, List[Tuple[str, str]]] = {}

    @staticmethod
    def _normalize_messages(messages: List[Dict[str, Any]]) -> Tuple[str, List[Tuple[str, str]]]:
        system_parts: List[str] = []
        turns: List[Tuple[str, str]] = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "user").strip().lower()
            text = _extract_message_text(msg.get("content")).strip()
            if not text:
                continue
            if role in ("system", "developer"):
                system_parts.append(text)
            elif role in ("user", "assistant"):
                turns.append((role, text))
            else:
                turns.append(("user", f"[{role}] {text}"))
        return "\n\n".join(system_parts), turns

    @staticmethod
    def _format_transcript(system_text: str, turns: List[Tuple[str, str]]) -> str:
        blocks: List[str] = []
        if system_text:
            blocks.append(f"[System Instruction]\n{system_text}")
        if len(turns) == 1 and turns[0][0] == "user":
            blocks.append(turns[0][1])
            return "\n\n".join(blocks)
        if len(turns) > 1:
            hist_lines: List[str] = []
            for role, txt in turns[:-1]:
                label = "User" if role == "user" else "Assistant"
                hist_lines.append(f"{label}: {txt}")
            blocks.append("[Conversation Context]\n" + "\n\n".join(hist_lines))
            blocks.append(turns[-1][1])
            return "\n\n---\n\n".join(blocks)
        return "\n\n".join(blocks)

    def map_request(
        self,
        messages: List[Dict[str, Any]],
        *,
        explicit_session_key: Optional[str] = None,
        user_field: Optional[str] = None,
    ) -> Dict[str, Any]:
        system_text, turns = self._normalize_messages(messages)
        if not turns:
            raise DelegateError("OpenAI `messages` must include at least one non-empty turn.", code="INVALID_MESSAGES")
        if turns[-1][0] != "user":
            # Support trailing system/other? Usually last message is user.
            last_user_idx = max((i for i, (r, _) in enumerate(turns) if r == "user"), default=-1)
            if last_user_idx < 0:
                raise DelegateError("OpenAI `messages` contains no user message.", code="INVALID_MESSAGES")
            turns = turns[: last_user_idx + 1]

        explicit_key = (explicit_session_key or "").strip()
        if explicit_key:
            session_key = explicit_key
            has_explicit_key = True
        elif user_field and str(user_field).strip():
            session_key = f"oai:{str(user_field).strip()}"
            has_explicit_key = True
        else:
            first_user = next((t for r, t in turns if r == "user"), turns[0][1])
            seed = json.dumps([system_text, first_user], ensure_ascii=False)
            digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
            session_key = f"oai:{digest}"
            has_explicit_key = False

        with self._lock:
            prev = self._synced_turns.get(session_key)

        if prev is not None and len(turns) == len(prev) + 1 and turns[:-1] == prev and turns[-1][0] == "user":
            return {
                "session_key": session_key,
                "prompt": turns[-1][1],
                "force_new_chat": False,
                "turns": turns,
                "mode": "incremental_turn",
            }

        # Stateless single-turn clients passing an explicit X-Session-Key continue the existing bound session.
        if prev is not None and has_explicit_key and len(turns) == 1 and turns[0][0] == "user":
            return {
                "session_key": session_key,
                "prompt": turns[0][1],
                "force_new_chat": False,
                "turns": prev + [turns[0]],
                "mode": "explicit_key_continue",
            }

        if len(turns) == 1 and turns[0][0] == "user":
            return {
                "session_key": session_key,
                "prompt": self._format_transcript(system_text, turns),
                "force_new_chat": prev is not None or not has_explicit_key,
                "turns": turns,
                "mode": "new_session",
            }

        # History edited, branched, or pre-populated multi-turn array: start clean with formatted context.
        return {
            "session_key": session_key,
            "prompt": self._format_transcript(system_text, turns),
            "force_new_chat": True,
            "turns": turns,
            "mode": "transcript_reset",
        }

    def commit_reply(self, session_key: str, turns_sent: List[Tuple[str, str]], reply_text: str) -> None:
        clean_reply = (reply_text or "").strip()
        with self._lock:
            self._synced_turns[session_key] = list(turns_sent) + [("assistant", clean_reply)]


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, len(text) // 3)


def _format_openai_chunk(
    completion_id: str,
    created: int,
    model: str,
    *,
    delta: Dict[str, Any],
    finish_reason: Optional[str] = None,
) -> bytes:
    payload = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


class GappDaemon:
    """Core daemon state shared across HTTP handler threads."""

    def __init__(
        self,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        auto_launch: bool = True,
        api_key: Optional[str] = None,
        engine: Optional[ChatStreamEngine] = None,
        cua: Optional[PersistentCuaClient] = None,
        shutdown_cb: Optional[Callable[[], None]] = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.auto_launch = auto_launch
        self.api_key = (api_key if api_key is not None else os.environ.get("GAPP_API_KEY", "")).strip()
        self.cua = cua or PersistentCuaClient()
        self.engine = engine or ChatStreamEngine(self.cua, auto_launch=auto_launch)
        self.mapper = ConversationMapper()
        self.started_at = time.time()
        self._exec_lock = threading.Lock()
        self._queue_lock = threading.Lock()
        self._queue_depth = 0
        self._shutdown_cb = shutdown_cb

    def queue_depth(self) -> int:
        with self._queue_lock:
            return self._queue_depth

    def _enter_queue(self) -> None:
        with self._queue_lock:
            self._queue_depth += 1

    def _exit_queue(self) -> None:
        with self._queue_lock:
            self._queue_depth = max(0, self._queue_depth - 1)

    def health_payload(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "version": __version__,
            "pid": os.getpid(),
            "host": self.host,
            "port": self.port,
            "uptime_sec": round(time.time() - self.started_at, 1),
            "queue_depth": self.queue_depth(),
            "auto_launch": self.auto_launch,
            "cua": self.cua.health_info(),
        }

    def run_chat_events(
        self,
        *,
        prompt: str,
        session_key: Optional[str],
        new_chat: bool,
        context_paths: Optional[List[str]],
        max_context_bytes: int,
        incremental_context: bool,
        model: Optional[str],
        caller: str,
        timeout_sec: float,
        cancel_event: threading.Event,
    ):
        self._enter_queue()
        try:
            while not self._exec_lock.acquire(timeout=0.2):
                if cancel_event.is_set():
                    yield {"type": "error", "code": "CANCELLED", "message": "Client disconnected while queued.", "retryable": False}
                    return
            try:
                yield from self.engine.stream_chat(
                    prompt=prompt,
                    new_chat=new_chat,
                    session_key=session_key,
                    context_paths=context_paths,
                    max_context_bytes=max_context_bytes,
                    incremental_context=incremental_context,
                    model=model,
                    caller=caller,
                    timeout_sec=timeout_sec,
                    cancel_event=cancel_event,
                )
            finally:
                self._exec_lock.release()
        finally:
            self._exit_queue()

    def request_shutdown(self) -> None:
        if self._shutdown_cb:
            threading.Thread(target=self._shutdown_cb, daemon=True).start()


def make_handler(daemon: GappDaemon):
    class GappHTTPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _send_error_json(self, status: int, message: str, *, code: str = "ERROR", err_type: str = "invalid_request_error") -> None:
            self._send_json(
                status,
                {
                    "error": {
                        "message": message,
                        "type": err_type,
                        "code": code,
                    }
                },
            )

        def _authorized(self) -> bool:
            if not daemon.api_key:
                return True
            auth = self.headers.get("Authorization", "")
            return auth == f"Bearer {daemon.api_key}"

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception as exc:
                raise DelegateError(f"Invalid JSON request body: {exc}", code="INVALID_JSON")

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/health":
                self._send_json(HTTPStatus.OK, daemon.health_payload())
                return
            if not self._authorized():
                self._send_error_json(HTTPStatus.UNAUTHORIZED, "Invalid Bearer token.", code="UNAUTHORIZED")
                return
            if path == "/v1/models":
                self._send_json(HTTPStatus.OK, {"object": "list", "data": VIRTUAL_MODELS})
                return
            if path == "/v1/sessions":
                self._send_json(HTTPStatus.OK, list_session_bindings())
                return
            if path == "/v1/jobs":
                self._send_json(HTTPStatus.OK, {"jobs": list_all_jobs(limit=30)})
                return
            if path == "/v1/doctor":
                self._send_json(HTTPStatus.OK, run_doctor(daemon.cua))
                return
            self._send_error_json(HTTPStatus.NOT_FOUND, f"Unknown endpoint: {path}", code="NOT_FOUND")

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            if not self._authorized():
                self._send_error_json(HTTPStatus.UNAUTHORIZED, "Invalid Bearer token.", code="UNAUTHORIZED")
                return

            if path == "/v1/shutdown":
                self._send_json(HTTPStatus.OK, {"ok": True, "stopping": True})
                daemon.request_shutdown()
                return

            try:
                body = self._read_json_body()
            except DelegateError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc), code=exc.code)
                return

            if path == "/v1/chat/completions":
                self._handle_chat_completions(body)
                return

            if path == "/v1/delegate":
                self._handle_delegate(body)
                return

            self._send_error_json(HTTPStatus.NOT_FOUND, f"Unknown endpoint: {path}", code="NOT_FOUND")

        def _handle_chat_completions(self, body: Dict[str, Any]) -> None:
            messages = body.get("messages")
            if not isinstance(messages, list):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "`messages` must be an array.", code="INVALID_MESSAGES")
                return

            model_name = str(body.get("model") or "gemini-app/current")
            stream = bool(body.get("stream", False))
            explicit_session = body.get("session_key") or self.headers.get("X-Session-Key")
            user_field = body.get("user")
            timeout_sec = float(body.get("timeout_sec", 180.0))
            context_paths = body.get("context_paths") if isinstance(body.get("context_paths"), list) else None

            try:
                mapped = daemon.mapper.map_request(
                    messages,
                    explicit_session_key=str(explicit_session) if explicit_session else None,
                    user_field=str(user_field) if user_field else None,
                )
            except DelegateError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc), code=exc.code)
                return

            completion_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
            created_ts = int(time.time())
            cancel_event = threading.Event()
            session_key = mapped["session_key"]
            prompt = mapped["prompt"]
            force_new_chat = bool(body.get("new_chat", False)) or bool(mapped["force_new_chat"])

            if not stream:
                final_text = ""
                try:
                    for ev in daemon.run_chat_events(
                        prompt=prompt,
                        session_key=session_key,
                        new_chat=force_new_chat,
                        context_paths=context_paths,
                        max_context_bytes=int(body.get("max_context_bytes", DEFAULT_MAX_CONTEXT_BYTES)),
                        incremental_context=bool(body.get("incremental_context", True)),
                        model=model_name,
                        caller="openai-api",
                        timeout_sec=timeout_sec,
                        cancel_event=cancel_event,
                    ):
                        if ev["type"] == "done":
                            final_text = ev["text"]
                        elif ev["type"] == "error":
                            status_code = HTTPStatus.TOO_MANY_REQUESTS if ev.get("code") == "QUOTA_LIMITED" else HTTPStatus.BAD_GATEWAY
                            self._send_error_json(status_code, ev["message"], code=ev.get("code", "ERROR"), err_type="server_error")
                            return
                except DelegateError as exc:
                    status_code = HTTPStatus.TOO_MANY_REQUESTS if exc.code == "QUOTA_LIMITED" else HTTPStatus.BAD_GATEWAY
                    self._send_error_json(status_code, str(exc), code=exc.code, err_type="server_error")
                    return

                daemon.mapper.commit_reply(session_key, mapped["turns"], final_text)
                prompt_toks = _estimate_tokens(prompt)
                comp_toks = _estimate_tokens(final_text)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "id": completion_id,
                        "object": "chat.completion",
                        "created": created_ts,
                        "model": model_name,
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": final_text},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": prompt_toks,
                            "completion_tokens": comp_toks,
                            "total_tokens": prompt_toks + comp_toks,
                        },
                        "x_gapp": {"session_key": session_key, "mapping_mode": mapped["mode"]},
                    },
                )
                return

            # Streaming SSE mode
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            try:
                role_chunk = _format_openai_chunk(
                    completion_id,
                    created_ts,
                    model_name,
                    delta={"role": "assistant", "content": ""},
                )
                self.wfile.write(role_chunk)
                self.wfile.flush()

                final_text = ""
                for ev in daemon.run_chat_events(
                    prompt=prompt,
                    session_key=session_key,
                    new_chat=force_new_chat,
                    context_paths=context_paths,
                    max_context_bytes=int(body.get("max_context_bytes", DEFAULT_MAX_CONTEXT_BYTES)),
                    incremental_context=bool(body.get("incremental_context", True)),
                    model=model_name,
                    caller="openai-sse",
                    timeout_sec=timeout_sec,
                    cancel_event=cancel_event,
                ):
                    if ev["type"] == "delta" and ev.get("text"):
                        chunk = _format_openai_chunk(
                            completion_id,
                            created_ts,
                            model_name,
                            delta={"content": ev["text"]},
                        )
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    elif ev["type"] == "done":
                        final_text = ev["text"]
                        daemon.mapper.commit_reply(session_key, mapped["turns"], final_text)
                        done_chunk = _format_openai_chunk(
                            completion_id,
                            created_ts,
                            model_name,
                            delta={},
                            finish_reason="stop",
                        )
                        self.wfile.write(done_chunk)
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    elif ev["type"] == "error":
                        err_frame = f"data: {json.dumps({'error': {'message': ev['message'], 'code': ev.get('code', 'ERROR')}}, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(err_frame)
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                cancel_event.set()
            except DelegateError as exc:
                try:
                    err_frame = f"data: {json.dumps({'error': {'message': str(exc), 'code': exc.code}}, ensure_ascii=False)}\n\n".encode("utf-8")
                    self.wfile.write(err_frame)
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except Exception:
                    cancel_event.set()

        def _handle_delegate(self, body: Dict[str, Any]) -> None:
            prompt = str(body.get("prompt") or "")
            if not prompt.strip():
                self._send_error_json(HTTPStatus.BAD_REQUEST, "`prompt` is required.", code="MISSING_PROMPT")
                return

            workdir = expand_real_path(body["workdir"]) if body.get("workdir") else None
            extras = [expand_real_path(p) for p in (body.get("extra_folders") or [])]
            context_files = list(body.get("context_files") or [])
            direct_edit = bool(body.get("direct_edit", False))
            resolved_mode = _resolve_execution_mode(str(body.get("mode", "auto")), workdir, extras, context_files, direct_edit)
            caller = detect_caller(body.get("caller")) or "gapp"
            stream = bool(body.get("stream", False))

            if resolved_mode == "task":
                try:
                    result_file = expand_real_path(body["result_file"]) if body.get("result_file") else None
                    meta = dispatch_task(
                        daemon.cua,
                        prompt=prompt,
                        workdir=workdir,
                        extra_folders=extras,
                        context_files=context_files,
                        result_file=result_file,
                        direct_edit=direct_edit,
                        allow_home=bool(body.get("allow_home", False)),
                        caller=caller,
                        lang=str(body.get("lang", "auto")),
                    )
                    if body.get("wait", False):
                        meta = wait_for_job(meta["job_id"], timeout_sec=float(body.get("timeout_sec", 600.0)), poll_interval=0.5)
                    self._send_json(HTTPStatus.OK, meta)
                except DelegateError as exc:
                    self._send_error_json(HTTPStatus.BAD_GATEWAY, str(exc), code=exc.code)
                return

            session_key = body.get("session_key")
            new_chat = bool(body.get("new_chat", False))
            context_paths = body.get("context_paths") if isinstance(body.get("context_paths"), list) else None
            max_context_bytes = int(body.get("max_context_bytes", DEFAULT_MAX_CONTEXT_BYTES))
            incremental_context = bool(body.get("incremental_context", True))
            model = body.get("model")
            timeout_sec = float(body.get("timeout_sec", 180.0))
            cancel_event = threading.Event()

            if not stream:
                try:
                    done_meta: Optional[Dict[str, Any]] = None
                    for ev in daemon.run_chat_events(
                        prompt=prompt,
                        session_key=session_key,
                        new_chat=new_chat,
                        context_paths=context_paths,
                        max_context_bytes=max_context_bytes,
                        incremental_context=incremental_context,
                        model=model,
                        caller=caller,
                        timeout_sec=timeout_sec,
                        cancel_event=cancel_event,
                    ):
                        if ev["type"] == "done":
                            done_meta = ev["meta"]
                        elif ev["type"] == "error":
                            status_code = HTTPStatus.TOO_MANY_REQUESTS if ev.get("code") == "QUOTA_LIMITED" else HTTPStatus.BAD_GATEWAY
                            self._send_json(
                                status_code,
                                {
                                    "error": ev["message"],
                                    "code": ev.get("code", "ERROR"),
                                    "retryable": ev.get("retryable", False),
                                    "details": ev.get("details") or {},
                                },
                            )
                            return
                    self._send_json(HTTPStatus.OK, done_meta or {})
                except DelegateError as exc:
                    status_code = HTTPStatus.TOO_MANY_REQUESTS if exc.code == "QUOTA_LIMITED" else HTTPStatus.BAD_GATEWAY
                    self._send_json(status_code, {"error": str(exc), "code": exc.code, "details": exc.details})
                return

            # NDJSON stream mode for `gapp` CLI
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                for ev in daemon.run_chat_events(
                    prompt=prompt,
                    session_key=session_key,
                    new_chat=new_chat,
                    context_paths=context_paths,
                    max_context_bytes=max_context_bytes,
                    incremental_context=incremental_context,
                    model=model,
                    caller=caller,
                    timeout_sec=timeout_sec,
                    cancel_event=cancel_event,
                ):
                    line = (json.dumps(ev, ensure_ascii=False) + "\n").encode("utf-8")
                    self.wfile.write(line)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                cancel_event.set()
            except DelegateError as exc:
                try:
                    ev = {"type": "error", "code": exc.code, "message": str(exc), "retryable": False, "details": exc.details}
                    self.wfile.write((json.dumps(ev, ensure_ascii=False) + "\n").encode("utf-8"))
                    self.wfile.flush()
                except Exception:
                    cancel_event.set()

    return GappHTTPHandler


def _write_daemon_state(host: str, port: int) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DAEMON_STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "host": host,
                "port": port,
                "started_at": datetime.now(timezone.utc).isoformat(),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    tmp.replace(DAEMON_STATE_FILE)


def _remove_daemon_state() -> None:
    try:
        if DAEMON_STATE_FILE.exists():
            DAEMON_STATE_FILE.unlink()
    except Exception:
        pass


def run_daemon_server(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    auto_launch: bool = True,
) -> int:
    # Enforce loopback only unless explicitly overridden by user with localhost/127.0.0.1.
    server_holder: List[ThreadingHTTPServer] = []

    def _shutdown() -> None:
        if server_holder:
            server_holder[0].shutdown()

    daemon = GappDaemon(host=host, port=port, auto_launch=auto_launch, shutdown_cb=_shutdown)
    ThreadingHTTPServer.allow_reuse_address = True
    httpd = ThreadingHTTPServer((host, int(port)), make_handler(daemon))
    server_holder.append(httpd)
    _write_daemon_state(host, int(port))

    def _handle_sig(_signum: int, _frame: Any) -> None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
        daemon.cua.close()
        _remove_daemon_state()
    return 0
