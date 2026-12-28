#!/usr/bin/env python3
"""Unit and local HTTP/SSE integration tests for Phase 4 (`gappd`, streaming, service, CLI)."""

import http.client
import json
import plistlib
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))

from gemini_app_delegate.daemon import ConversationMapper, GappDaemon, make_handler  # noqa: E402
from gemini_app_delegate.gapp_cli import build_prompt_parser, compose_piped_prompt  # noqa: E402
from gemini_app_delegate.service import build_launchd_plist  # noqa: E402
from gemini_app_delegate.streaming import (  # noqa: E402
    IncrementalContextTracker,
    MonotonicStreamTracker,
    TokenBucketLimiter,
    _extract_streaming_reply,
    resolve_model_target,
)


class TestTokenBucketAndModelRouting(unittest.TestCase):
    def test_token_bucket_allows_burst_then_throttles(self):
        limiter = TokenBucketLimiter(capacity=3.0, refill_per_sec=5.0)
        t0 = time.monotonic()
        waits = [limiter.acquire() for _ in range(3)]
        burst_elapsed = time.monotonic() - t0
        self.assertTrue(all(w == 0.0 for w in waits))
        self.assertLess(burst_elapsed, 0.08)

        t1 = time.monotonic()
        wait4 = limiter.acquire()
        self.assertGreater(wait4, 0.05)
        self.assertGreaterEqual(time.monotonic() - t1, 0.15)

    def test_resolve_model_target(self):
        self.assertIsNone(resolve_model_target(None))
        self.assertIsNone(resolve_model_target("current"))
        self.assertIsNone(resolve_model_target("gemini-app/current"))
        self.assertIn("Flash", resolve_model_target("gemini-app/fast"))
        self.assertIn("Neon 高", resolve_model_target("gemini-app/deep"))
        self.assertEqual(resolve_model_target("CustomModel"), ["CustomModel"])


class TestMonotonicStreamTracker(unittest.TestCase):
    def test_skips_transient_banners_and_streams_strict_deltas(self):
        tr = MonotonicStreamTracker()
        self.assertEqual(tr.feed("正在思考..."), "")
        self.assertEqual(tr.feed("Searching web..."), "")
        self.assertEqual(tr.feed("Hello"), "Hello")
        self.assertEqual(tr.feed("Hello world"), " world")
        # Layout shift that doesn't start with emitted text is held back safely
        self.assertEqual(tr.feed("Modified hello"), "")
        tail, rewritten = tr.finalize("Hello world!")
        self.assertEqual(tail, "!")
        self.assertFalse(rewritten)

    def test_finalize_detects_rewrite_cleanly(self):
        tr = MonotonicStreamTracker()
        self.assertEqual(tr.feed("Draft answer"), "Draft answer")
        tail, rewritten = tr.finalize("Final corrected answer")
        self.assertTrue(rewritten)
        self.assertEqual(tail, "Final corrected answer")

    def test_extract_streaming_reply_does_not_leak_previous_turn(self):
        els = [
            {"role": "AXHeading", "label": "Turn 1 user", "frame": {"x": 380, "y": 100}},
            {"role": "AXStaticText", "label": "Turn 1 reply", "frame": {"x": 380, "y": 140}},
            {"role": "AXButton", "automation_id": "copy-button", "label": "复制回答", "frame": {"x": 380, "y": 170}},
            {"role": "AXHeading", "label": "Turn 2 user", "frame": {"x": 380, "y": 210}},
            {"role": "AXStaticText", "label": "Turn 2 streaming", "frame": {"x": 380, "y": 250}},
            {"role": "AXButton", "automation_id": "stop_button", "label": "停止回答", "frame": {"x": 900, "y": 900}},
        ]
        # Before Turn 2 copy-button appears (copy_count=1 < target_copies=2), must ONLY return Turn 2 text!
        self.assertEqual(_extract_streaming_reply(els, None, target_copies=2), "Turn 2 streaming")
        # Before Turn 2 heading mounts, must return empty string (never Turn 1 reply!)
        self.assertEqual(_extract_streaming_reply(els[:3], None, target_copies=2), "")


class TestIncrementalContextTracker(unittest.TestCase):
    def test_full_then_unchanged_then_diff_and_fallback(self):
        tracker = IncrementalContextTracker()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = root / "a.py"
            f2 = root / "b.py"
            f3 = root / "c.py"
            f1.write_text("def a():\n" + "".join(f"    x{i} = {i}\n" for i in range(20)) + "    return 1\n", encoding="utf-8")
            f2.write_text("def b():\n" + "".join(f"    y{i} = {i}\n" for i in range(20)) + "    return 2\n", encoding="utf-8")
            f3.write_text("def c():\n" + "".join(f"    z{i} = {i}\n" for i in range(20)) + "    return 3\n", encoding="utf-8")

            # Turn 1: full snapshot
            p1, s1, pend1 = tracker.compose(
                "Review",
                [str(root)],
                session_key="s1",
                conversation_id="c_1",
            )
            self.assertIn("[Local Context Attached", p1)
            self.assertEqual(s1["included_count"], 3)
            tracker.commit("s1", "c_1", pend1)

            # Turn 2: unchanged
            p2, s2, pend2 = tracker.compose(
                "Follow up",
                [str(root)],
                session_key="s1",
                conversation_id="c_1",
            )
            self.assertIn("[Local Context Unchanged", p2)
            self.assertEqual(s2["mode"], "incremental_unchanged")
            tracker.commit("s1", "c_1", pend2)

            # Turn 3: 1 of 3 files modified -> incremental diff
            f1.write_text("def a():\n" + "".join(f"    x{i} = {i}\n" for i in range(20)) + "    return 42\n", encoding="utf-8")
            p3, s3, pend3 = tracker.compose(
                "Check change",
                [str(root)],
                session_key="s1",
                conversation_id="c_1",
            )
            self.assertIn("[Local Context Incremental Diff", p3)
            self.assertIn("-    return 1", p3)
            self.assertIn("+    return 42", p3)
            self.assertEqual(s3["mode"], "incremental_diff")
            tracker.commit("s1", "c_1", pend3)

            # Turn 4: new conversation id -> full snapshot again
            p4, s4, _ = tracker.compose(
                "Fresh chat",
                [str(root)],
                session_key="s1",
                conversation_id="c_2",
            )
            self.assertIn("[Local Context Attached", p4)


class TestConversationMapper(unittest.TestCase):
    def test_stateless_messages_to_stateful_delta(self):
        mapper = ConversationMapper()
        m1 = mapper.map_request(
            [
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": "Hi"},
            ]
        )
        self.assertEqual(m1["mode"], "new_session")
        self.assertTrue(m1["force_new_chat"])
        self.assertIn("Be concise.", m1["prompt"])
        mapper.commit_reply(m1["session_key"], m1["turns"], "Hello there!")

        # Turn 2 appends assistant + new user message -> only latest user sent!
        m2 = mapper.map_request(
            [
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": "Hi"},
                {"role": "assistant", "content": "Hello there!"},
                {"role": "user", "content": "Remember my first word?"},
            ]
        )
        self.assertEqual(m2["session_key"], m1["session_key"])
        self.assertFalse(m2["force_new_chat"])
        self.assertEqual(m2["mode"], "incremental_turn")
        self.assertEqual(m2["prompt"], "Remember my first word?")

    def test_explicit_session_key_continuation(self):
        mapper = ConversationMapper()
        m1 = mapper.map_request([{"role": "user", "content": "First"}], explicit_session_key="topic-x")
        mapper.commit_reply("topic-x", m1["turns"], "Ack")
        m2 = mapper.map_request([{"role": "user", "content": "Second"}], explicit_session_key="topic-x")
        self.assertEqual(m2["session_key"], "topic-x")
        self.assertFalse(m2["force_new_chat"])
        self.assertEqual(m2["mode"], "explicit_key_continue")
        self.assertEqual(m2["prompt"], "Second")


class _FakeCua:
    def health_info(self):
        return {"binary": "/opt/homebrew/bin/cua-driver", "persistent_mcp_alive": True}

    def close(self):
        return None


class _FakeEngine:
    def __init__(self):
        self.calls = []

    def stream_chat(self, **kwargs):
        self.calls.append(kwargs)
        prompt = kwargs["prompt"]
        yield {"type": "dispatched", "job_id": "gem-test", "session_key": kwargs.get("session_key"), "dispatch_ms": 120}
        yield {"type": "delta", "text": "Hello "}
        yield {"type": "delta", "text": f"[{prompt}]"}
        yield {
            "type": "done",
            "text": f"Hello [{prompt}]",
            "tail_delta": "",
            "rewritten": False,
            "meta": {"job_id": "gem-test", "status": "completed", "content": f"Hello [{prompt}]"},
        }


class TestDaemonHttpAndSse(unittest.TestCase):
    def setUp(self):
        self.fake_engine = _FakeEngine()
        self.daemon = GappDaemon(
            host="127.0.0.1",
            port=0,
            api_key="secret-test-key",
            engine=self.fake_engine,
            cua=_FakeCua(),
        )
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.daemon))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)

    def _req(self, method, path, body=None, auth="Bearer secret-test-key"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        if auth:
            headers["Authorization"] = auth
        raw = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw = json.dumps(body).encode("utf-8")
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8")
        conn.close()
        return resp.status, data

    def test_health_auth_models_and_openai_completions(self):
        st, raw = self._req("GET", "/health", auth=None)
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["ok"])

        st, _ = self._req("GET", "/v1/models", auth=None)
        self.assertEqual(st, 401)

        st, raw = self._req("GET", "/v1/models")
        self.assertEqual(st, 200)
        ids = [m["id"] for m in json.loads(raw)["data"]]
        self.assertIn("gemini-app/current", ids)
        self.assertIn("gemini-app/fast", ids)

        # Turn 1 non-streaming
        st, raw = self._req(
            "POST",
            "/v1/chat/completions",
            {"model": "gemini-app/fast", "messages": [{"role": "user", "content": "Ping"}]},
        )
        self.assertEqual(st, 200)
        msg1 = json.loads(raw)["choices"][0]["message"]["content"]
        self.assertEqual(msg1, "Hello [Ping]")

        # Turn 2 streaming SSE (should only forward "Pong", not full transcript!)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(
            "POST",
            "/v1/chat/completions",
            body=json.dumps(
                {
                    "model": "gemini-app/fast",
                    "stream": True,
                    "messages": [
                        {"role": "user", "content": "Ping"},
                        {"role": "assistant", "content": "Hello [Ping]"},
                        {"role": "user", "content": "Pong"},
                    ],
                }
            ).encode("utf-8"),
            headers={"Authorization": "Bearer secret-test-key", "Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        sse_raw = resp.read().decode("utf-8")
        conn.close()

        self.assertIn("data: [DONE]", sse_raw)
        chunks = [
            json.loads(line[len("data: ") :])
            for line in sse_raw.splitlines()
            if line.startswith("data: ") and line != "data: [DONE]"
        ]
        combined = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
        self.assertEqual(combined, "Hello [Pong]")
        self.assertEqual(self.fake_engine.calls[1]["prompt"], "Pong")
        self.assertFalse(self.fake_engine.calls[1]["new_chat"])


class TestServicePlistAndCliHelpers(unittest.TestCase):
    def test_build_launchd_plist_serializes_cleanly(self):
        plist_obj = build_launchd_plist(
            ["~/.local/bin/gemini-app-delegate"],
            host="127.0.0.1",
            port=18789,
            auto_launch=True,
            home_dir=Path("/tmp/fake-home"),
        )
        raw_xml = plistlib.dumps(plist_obj)
        parsed = plistlib.loads(raw_xml)
        self.assertEqual(parsed["Label"], "com.gemini-app-delegate.gappd")
        self.assertTrue(parsed["RunAtLoad"])
        self.assertTrue(parsed["KeepAlive"])
        self.assertIn("/opt/homebrew/bin", parsed["EnvironmentVariables"]["PATH"])
        self.assertEqual(parsed["ProgramArguments"][-4:], ["--host", "127.0.0.1", "--port", "18789"])

    def test_gapp_cli_piped_prompt_and_parser(self):
        self.assertEqual(compose_piped_prompt(["review"], "diff line"), "[Piped Input]\n```\ndiff line\n```\n\nreview")
        self.assertEqual(compose_piped_prompt([], "only stdin"), "only stdin")
        args = build_prompt_parser().parse_args(["-s", "arch", "-m", "fast", "-c", "src", "explain"])
        self.assertEqual(args.session, "arch")
        self.assertEqual(args.model, "fast")
        self.assertEqual(args.context, ["src"])
        self.assertEqual(args.prompt, ["explain"])


if __name__ == "__main__":
    unittest.main()
