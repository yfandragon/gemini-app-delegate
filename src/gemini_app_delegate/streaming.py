#!/usr/bin/env python3
"""
High-speed streaming bridge engine:
  - TokenBucketLimiter (burst-friendly rate protection)
  - IncrementalContextTracker (diff-based context updates per bound session)
  - MonotonicStreamTracker (glitch-free AX delta extraction)
  - ChatStreamEngine (micro-polling dispatch, live AX streaming, slim verify, async conversation capture)
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional, Tuple

from .cli import (
    COPY_BTN_IDS,
    COPY_BTN_LABELS,
    DEFAULT_MAX_CONTEXT_BYTES,
    DISCLAIMER_PREFIXES,
    HARD_MAX_CONTEXT_BYTES,
    INPUT_TEXTAREA_LABELS,
    MAX_SINGLE_CONTEXT_FILE_BYTES,
    STOP_BTN_IDS,
    STOP_BTN_LABELS,
    UI_ADAPTER,
    DelegateError,
    _clean_ax_reply_text,
    _collect_dir_files,
    _extract_latest_chat_reply,
    _is_binary_file,
    _is_copy_button,
    _is_sensitive_filename,
    _write_chat_state,
    compose_chat_prompt,
    dispatch_lock,
    get_session_binding,
    make_job_id,
    save_job,
    upsert_session_binding,
)
from .cua_session import PersistentCuaClient

MODEL_TIER_ALIASES: Dict[str, Optional[List[str]]] = {
    "current": None,
    "default": None,
    "gemini-app": None,
    "gemini-app/current": None,
    "fast": ["快速", "Flash", "Fast", "低"],
    "gemini-app/fast": ["快速", "Flash", "Fast", "低"],
    "deep": ["Neon 高", "Hydrogen 高", "思考", "Pro", "Thinking", "高"],
    "pro": ["Neon 高", "Hydrogen 高", "思考", "Pro", "Thinking", "高"],
    "high": ["Neon 高", "Hydrogen 高", "思考", "Pro", "Thinking", "高"],
    "gemini-app/deep": ["Neon 高", "Hydrogen 高", "思考", "Pro", "Thinking", "高"],
}

_TRANSIENT_PREFIXES = (
    "正在思考",
    "思考中",
    "正在搜索",
    "搜索中",
    "正在分析",
    "正在生成",
    "Thinking",
    "Searching",
    "Analyzing",
    "Generating",
    "Loading",
)


def resolve_model_target(model_spec: Optional[str]) -> Optional[List[str]]:
    """Map virtual model tiers (`current`, `fast`, `deep`) to UI selector substrings."""
    if model_spec is None:
        return None
    raw = str(model_spec).strip()
    if not raw:
        return None
    low = raw.lower()
    if low in MODEL_TIER_ALIASES:
        return MODEL_TIER_ALIASES[low]
    return [raw]


class TokenBucketLimiter:
    """Thread-safe token bucket allowing short bursts while smoothing sustained traffic."""

    def __init__(self, capacity: float = 3.0, refill_per_sec: float = 1.0 / 3.0):
        self.capacity = max(1.0, float(capacity))
        self.refill_per_sec = max(0.05, float(refill_per_sec))
        self._tokens = self.capacity
        self._last_ts = time.monotonic()
        self._lock = threading.Lock()

    def _refill_locked(self, now: float) -> None:
        elapsed = max(0.0, now - self._last_ts)
        self._tokens = min(self.capacity, self._tokens + elapsed * self.refill_per_sec)
        self._last_ts = now

    def acquire(self, cancel_event: Optional[threading.Event] = None) -> float:
        waited = 0.0
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise DelegateError("Request cancelled while waiting for rate limiter.", code="CANCELLED")
            with self._lock:
                now = time.monotonic()
                self._refill_locked(now)
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return waited
                need = (1.0 - self._tokens) / self.refill_per_sec
            sleep_for = min(max(0.05, need), 0.25)
            time.sleep(sleep_for)
            waited += sleep_for


class IncrementalContextTracker:
    """Tracks packed local file hashes per `(session_key, conversation_id)` and emits compact diffs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snapshots: Dict[Tuple[str, str], Dict[str, Dict[str, str]]] = {}

    @staticmethod
    def _collect_current_files(
        paths: List[str],
    ) -> Tuple[Dict[str, Dict[str, str]], List[Dict[str, str]]]:
        seen: set[Path] = set()
        candidates: List[Tuple[Path, str]] = []
        skipped: List[Dict[str, str]] = []

        for raw in paths:
            if not str(raw).strip():
                continue
            expanded = Path(os.path.expanduser(str(raw))).resolve()
            if not expanded.exists():
                skipped.append({"path": str(raw), "reason": "not_found"})
                continue
            if expanded.is_file():
                if expanded not in seen:
                    seen.add(expanded)
                    candidates.append((expanded, str(raw)))
            elif expanded.is_dir():
                for fpath in _collect_dir_files(expanded):
                    if fpath not in seen:
                        seen.add(fpath)
                        try:
                            disp = f"{expanded.name}/{fpath.relative_to(expanded)}"
                        except ValueError:
                            disp = str(fpath)
                        candidates.append((fpath, disp))
            else:
                skipped.append({"path": str(raw), "reason": "unsupported_type"})

        current: Dict[str, Dict[str, str]] = {}
        for fpath, disp in candidates:
            if _is_sensitive_filename(fpath):
                skipped.append({"path": disp, "reason": "sensitive"})
                continue
            if _is_binary_file(fpath):
                skipped.append({"path": disp, "reason": "binary"})
                continue
            try:
                raw_text = fpath.read_text(encoding="utf-8", errors="replace")
            except Exception as exc:
                skipped.append({"path": disp, "reason": f"read_error:{type(exc).__name__}"})
                continue
            encoded = raw_text.encode("utf-8")
            if len(encoded) > MAX_SINGLE_CONTEXT_FILE_BYTES:
                raw_text = encoded[:MAX_SINGLE_CONTEXT_FILE_BYTES].decode("utf-8", errors="ignore") + "\n... [file truncated]"
            sha = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
            current[disp] = {"sha256": sha, "text": raw_text, "ext": fpath.suffix.lstrip(".").lower()}
        return current, skipped

    def compose(
        self,
        prompt: str,
        context_paths: Optional[List[str]],
        *,
        session_key: str,
        conversation_id: Optional[str],
        max_context_bytes: int = DEFAULT_MAX_CONTEXT_BYTES,
        new_chat: bool = False,
        incremental: bool = True,
    ) -> Tuple[str, Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """
        Returns `(final_prompt, context_summary, pending_commit_payload)`.
        Caller should pass `pending_commit_payload` to `commit(...)` after dispatch succeeds.
        """
        clean_paths = [str(p) for p in (context_paths or []) if str(p).strip()]
        if not clean_paths:
            return prompt, None, None

        conv = (conversation_id or "").strip()
        if not incremental or new_chat or not conv:
            combined, summary = compose_chat_prompt(prompt, clean_paths, max_context_bytes=max_context_bytes)
            current, _ = self._collect_current_files(clean_paths)
            return combined, summary, {"session_key": session_key, "snapshot": current}

        with self._lock:
            prev = self._snapshots.get((session_key, conv))

        if not prev:
            combined, summary = compose_chat_prompt(prompt, clean_paths, max_context_bytes=max_context_bytes)
            current, _ = self._collect_current_files(clean_paths)
            return combined, summary, {"session_key": session_key, "snapshot": current}

        current, skipped = self._collect_current_files(clean_paths)
        if not current:
            raise DelegateError(
                "No readable non-sensitive text files found in context_paths.",
                code="CONTEXT_EMPTY",
                details={"skipped_files": skipped[:30]},
            )

        changed_files: List[str] = []
        added_files: List[str] = []
        deleted_files: List[str] = [p for p in prev if p not in current]

        for disp, info in current.items():
            if disp not in prev:
                added_files.append(disp)
            elif prev[disp]["sha256"] != info["sha256"]:
                changed_files.append(disp)

        total_count = max(1, len(current))
        dirty_count = len(changed_files) + len(added_files) + len(deleted_files)
        if dirty_count == 0:
            header = f"[Local Context Unchanged ({len(current)} file(s), 0 modified since last turn)]"
            summary = {
                "mode": "incremental_unchanged",
                "included_count": len(current),
                "changed_count": 0,
                "total_bytes": 0,
                "skipped_files": skipped[:30],
            }
            return f"{header}\n\n{prompt.strip()}", summary, {"session_key": session_key, "snapshot": current}

        # Fall back to full snapshot if >50% of files changed.
        if dirty_count > max(2, int(total_count * 0.5)):
            combined, summary = compose_chat_prompt(prompt, clean_paths, max_context_bytes=max_context_bytes)
            summary["mode"] = "full_fallback_many_changes"
            return combined, summary, {"session_key": session_key, "snapshot": current}

        diff_blocks: List[str] = []
        for disp in sorted(changed_files):
            old_lines = prev[disp]["text"].splitlines(keepends=True)
            new_lines = current[disp]["text"].splitlines(keepends=True)
            udiff = "".join(
                difflib.unified_diff(
                    old_lines,
                    new_lines,
                    fromfile=f"a/{disp}",
                    tofile=f"b/{disp}",
                    n=3,
                )
            ).rstrip()
            if udiff:
                diff_blocks.append(f"### Modified: `{disp}`\n```diff\n{udiff}\n```")

        for disp in sorted(added_files):
            ext = current[disp].get("ext", "")
            txt = current[disp]["text"].rstrip()
            diff_blocks.append(f"### Added: `{disp}`\n```{ext}\n{txt}\n```")

        if deleted_files:
            del_list = "\n".join(f"- `{p}`" for p in sorted(deleted_files))
            diff_blocks.append(f"### Deleted Files\n{del_list}")

        diff_body = "\n\n".join(diff_blocks)
        budget = max(1024, min(int(max_context_bytes), HARD_MAX_CONTEXT_BYTES))
        prev_bytes = sum(len(v["text"].encode("utf-8")) for v in prev.values())
        diff_bytes = len(diff_body.encode("utf-8"))

        # If diff is larger than 60% of full snapshot or exceeds budget, use full snapshot safely.
        if diff_bytes > budget or (prev_bytes > 0 and diff_bytes > int(prev_bytes * 0.6)):
            combined, summary = compose_chat_prompt(prompt, clean_paths, max_context_bytes=max_context_bytes)
            summary["mode"] = "full_fallback_large_diff"
            return combined, summary, {"session_key": session_key, "snapshot": current}

        header = (
            f"[Local Context Incremental Diff "
            f"(modified={len(changed_files)}, added={len(added_files)}, deleted={len(deleted_files)}, "
            f"{diff_bytes} bytes)]"
        )
        summary = {
            "mode": "incremental_diff",
            "included_count": len(current),
            "changed_count": len(changed_files),
            "added_count": len(added_files),
            "deleted_count": len(deleted_files),
            "total_bytes": diff_bytes,
            "skipped_files": skipped[:30],
        }
        return f"{header}\n\n{diff_body}\n\n---\n\n{prompt.strip()}", summary, {
            "session_key": session_key,
            "snapshot": current,
        }

    def commit(self, session_key: str, conversation_id: Optional[str], pending: Optional[Dict[str, Any]]) -> None:
        if not pending or not conversation_id:
            return
        conv = conversation_id.strip()
        if not conv:
            return
        snapshot = pending.get("snapshot")
        if not isinstance(snapshot, dict):
            return
        with self._lock:
            self._snapshots[(session_key, conv)] = snapshot


class MonotonicStreamTracker:
    """
    Produces strictly monotonic text deltas from AX snapshots.
    Prevents garbled output when Gemini.app shows transient status text or collapses thinking blocks.
    """

    def __init__(self) -> None:
        self.emitted: str = ""
        self.last_observed: str = ""

    @staticmethod
    def is_transient_banner(text: str) -> bool:
        s = text.strip()
        if not s or len(s) > 60:
            return False
        low = s.lower()
        return any(s.startswith(p) or low.startswith(p.lower()) for p in _TRANSIENT_PREFIXES) and "\n" not in s

    def feed(self, raw_text: str) -> str:
        cleaned = _clean_ax_reply_text(raw_text or "")
        if not cleaned:
            return ""
        self.last_observed = cleaned

        if not self.emitted:
            if self.is_transient_banner(cleaned):
                return ""
            self.emitted = cleaned
            return cleaned

        if cleaned.startswith(self.emitted):
            delta = cleaned[len(self.emitted) :]
            if delta:
                self.emitted = cleaned
            return delta

        # Non-monotonic intermediate layout shift: hold back until stable or finalize.
        return ""

    def finalize(self, final_text: str) -> Tuple[str, bool]:
        cleaned = _clean_ax_reply_text(final_text or "")
        if not cleaned:
            return "", False
        if not self.emitted:
            self.emitted = cleaned
            return cleaned, False
        if cleaned.startswith(self.emitted):
            tail = cleaned[len(self.emitted) :]
            self.emitted = cleaned
            return tail, False

        # Find longest common prefix so we only note a rewrite when earlier text actually changed.
        limit = min(len(self.emitted), len(cleaned))
        lcp = 0
        while lcp < limit and self.emitted[lcp] == cleaned[lcp]:
            lcp += 1
        tail = cleaned[lcp:]
        self.emitted = cleaned
        return tail, True


def _is_stop_button(el: Dict[str, Any]) -> bool:
    if el.get("role") != "AXButton":
        return False
    aid = str(el.get("automation_id") or el.get("identifier") or "")
    lbl = str(el.get("label") or "")
    return aid in STOP_BTN_IDS or lbl in STOP_BTN_LABELS


def _find_quota_error(elements: List[Dict[str, Any]]) -> str:
    copy_indices = [idx for idx, el in enumerate(elements) if _is_copy_button(el)]
    start_idx = copy_indices[-1] + 1 if copy_indices else 0
    patterns = [p.lower() for p in UI_ADAPTER["quota_error_patterns"]]
    for el in elements[start_idx:]:
        role = str(el.get("role") or "")
        aid = str(el.get("automation_id") or el.get("identifier") or "")
        if aid.startswith("sidebar."):
            continue
        frame = el.get("frame") if isinstance(el.get("frame"), dict) else {}
        if frame and float(frame.get("x", 400)) < 300 and role not in ("AXSheet", "AXDialog"):
            continue
        lbl = str(el.get("label") or "")
        if lbl in INPUT_TEXTAREA_LABELS:
            continue
        txt = str(lbl or el.get("description") or el.get("value") or el.get("title") or "").strip()
        if not txt:
            continue
        low = txt.lower()
        if any(pat in low for pat in patterns):
            return txt[:300]
    return ""


def _find_selected_sidebar_conv(elements: List[Dict[str, Any]]) -> Tuple[str, str]:
    prefix = UI_ADAPTER["conversation_id_prefix"]
    for el in elements:
        if el.get("role") != "AXButton":
            continue
        aid = str(el.get("automation_id") or el.get("identifier") or "")
        if aid.startswith(prefix) and el.get("selected") is True:
            return aid[len(prefix) :], str(el.get("label") or el.get("title") or "")
    return "", ""


def _extract_window_title(elements: List[Dict[str, Any]]) -> str:
    for el in elements:
        if el.get("role") == "AXWindow":
            return str(el.get("title") or el.get("label") or "")
    return ""


_STREAM_SKIP_IDS = frozenset(
    {
        "thumb-up-unselected",
        "thumb-down-unselected",
        "thumb-up-selected",
        "thumb-down-selected",
        "copy-button",
        "cua_artifact_open_button",
        "sidebar_toggle",
        "sidebar_header_search",
        "share_button",
        "collapse_button",
        "more_button",
        "mic_button",
        "send_button",
        "stop_button",
        "tab_stop_model_selector",
        "chat-input-mode-ask",
        "chat-input-mode-assign",
    }
)
_STREAM_SKIP_LABELS = frozenset(
    {
        "答得好",
        "答得不好",
        "重新生成",
        "复制回答",
        "更多操作",
        "打开",
        "已收起",
        "展开",
        "共享屏幕",
        "附加",
        "发起新对话",
        "搜索",
        "打开/关闭边栏",
        "分享对话",
        "Regenerate",
        "More",
        "Open",
    }
)


def _extract_streaming_reply(
    elements: List[Dict[str, Any]],
    observations: Optional[List[Dict[str, Any]]],
    target_copies: int,
) -> str:
    """
    Extract ONLY the current turn's reply text, whether mid-stream (before its copy_button
    appears) or completed (copy_count >= target_copies). Never leaks the prior turn's reply.
    """
    copy_indices = [idx for idx, el in enumerate(elements) if _is_copy_button(el)]
    if len(copy_indices) >= target_copies:
        return _extract_latest_chat_reply(elements, observations)

    search_from = copy_indices[-1] + 1 if copy_indices else 0
    heading_idx: Optional[int] = None
    for idx in range(search_from, len(elements)):
        el = elements[idx]
        role = str(el.get("role") or "")
        aid = str(el.get("automation_id") or el.get("identifier") or "")
        if role == "AXHeading" or aid.startswith("userMessage."):
            heading_idx = idx

    if heading_idx is None:
        return ""

    collected: List[str] = []
    for idx in range(heading_idx + 1, len(elements)):
        el = elements[idx]
        role = str(el.get("role") or "")
        aid = str(el.get("automation_id") or el.get("identifier") or "")
        lbl = str(el.get("label") or "")
        desc = str(el.get("description") or "")
        val = str(el.get("value") or "")
        frame = el.get("frame") if isinstance(el.get("frame"), dict) else {}

        if aid in ("share_button", "collapse_button", "more_button") or role in ("AXMenuBar", "AXMenuBarItem"):
            break
        if aid.startswith("sidebar.") or role in ("AXButton", "AXToolbar", "AXRow", "AXTextArea", "AXScrollArea"):
            continue
        if frame and float(frame.get("x", 400)) < 300:
            continue
        if aid in _STREAM_SKIP_IDS or lbl in _STREAM_SKIP_LABELS:
            continue
        if lbl in INPUT_TEXTAREA_LABELS or desc in INPUT_TEXTAREA_LABELS:
            continue

        text = _clean_ax_reply_text(lbl or desc or val)
        if not text:
            continue
        if text == "info" or any(text.startswith(p) for p in DISCLAIMER_PREFIXES):
            continue
        if not collected or text != collected[-1]:
            collected.append(text)

    if collected:
        return _clean_ax_reply_text("\n\n".join(collected))

    if observations:
        min_y = float((elements[heading_idx].get("frame") or {}).get("y", 0.0))
        obs_texts: List[str] = []
        for ob in observations:
            frame = ob.get("frame") if isinstance(ob.get("frame"), dict) else {}
            ox = float(frame.get("x", 0.0))
            oy = float(frame.get("y", 0.0))
            if ox < 300 or oy <= min_y:
                continue
            txt = _clean_ax_reply_text(str(ob.get("label") or ob.get("value") or ""))
            if not txt or txt == "info" or any(txt.startswith(p) for p in DISCLAIMER_PREFIXES):
                continue
            if not obs_texts or txt != obs_texts[-1]:
                obs_texts.append(txt)
        if obs_texts:
            return _clean_ax_reply_text("\n\n".join(obs_texts))

    return ""


def _build_fast_dispatch_js(
    pid: int,
    wid: int,
    prompt: str,
    *,
    force_new_chat: bool,
    target_model_patterns: Optional[List[str]],
    bound_conversation_id: Optional[str],
    bound_title: Optional[str],
) -> str:
    """
    Micro-polling background Chat dispatch JS.
    Replaces fixed 320-400ms sleeps with 50ms conditional checks and NEVER falls back to foreground.
    """
    payload = json.dumps(
        {
            "pid": pid,
            "wid": wid,
            "prompt": prompt,
            "forceNewChat": force_new_chat,
            "targetModelPatterns": target_model_patterns or [],
            "boundConvId": bound_conversation_id or "",
            "boundTitle": bound_title or "",
            "ui": UI_ADAPTER,
        },
        ensure_ascii=False,
    )
    return f"""
const cfg = {payload};
const {{ pid, wid, prompt, forceNewChat, targetModelPatterns, boundConvId, boundTitle, ui }} = cfg;
const t0 = Date.now();

async function getEls(maxDepth = 16, maxEls = 450, query = null) {{
  const args = {{
    pid, window_id: wid,
    include_accessibility_tree: true,
    include_screenshot: false,
    max_depth: maxDepth,
    max_elements: maxEls,
    timeout_ms: 4500,
    tree_format: "elements"
  }};
  if (query) args.query = query;
  return await cua.call("get_window_state", args);
}}

function elId(el) {{
  return String(el.automation_id || el.identifier || "");
}}

function findBy(els, {{roles, ids, labels}}) {{
  return els.find(el => {{
    if (roles && !roles.includes(el.role)) return false;
    const aid = elId(el);
    const lbl = String(el.label || "");
    const desc = String(el.description || "");
    const title = String(el.title || "");
    if (ids && ids.includes(aid)) return true;
    if (labels && labels.some(l => l === lbl || l === desc || l === title)) return true;
    return false;
  }});
}}

function isCopyBtn(el) {{
  if (el.role !== "AXButton") return false;
  return ui.copy_btn_ids.includes(elId(el)) || ui.copy_btn_labels.includes(String(el.label || ""));
}}

function detectTaskUi(els, inputTa) {{
  if (findBy(els, {{roles: ["AXButton"], ids: ui.task_ui_ids, labels: ui.task_ui_labels}})) return true;
  if (inputTa && ui.task_input_labels.includes(String(inputTa.label || ""))) return true;
  return false;
}}

function findInputArea(els) {{
  const byLbl = els.find(e => e.role === "AXTextArea" && (ui.input_textarea_labels.includes(String(e.label || "")) || ui.input_textarea_labels.includes(String(e.description || ""))));
  if (byLbl) return byLbl;
  const scrollArea = els.find(e => e.role === "AXScrollArea");
  if (scrollArea) {{
    const child = els.find(e => e.role === "AXTextArea" && e.parent_index === scrollArea.element_index);
    if (child) return child;
  }}
  return els.find(e => e.role === "AXTextArea");
}}

function findSidebarConvs(els) {{
  const out = [];
  for (const el of els) {{
    if (el.role !== "AXButton") continue;
    const aid = elId(el);
    if (!aid.startsWith(ui.conversation_id_prefix)) continue;
    out.push({{
      el,
      convId: aid.slice(ui.conversation_id_prefix.length),
      title: String(el.label || el.title || ""),
      selected: el.selected === true
    }});
  }}
  return out;
}}

function windowMatchesTitle(winTitle, savedTitle) {{
  if (!winTitle || !savedTitle || savedTitle === "Gemini") return false;
  if (winTitle === savedTitle) return true;
  if (savedTitle.startsWith("Gemini - ")) return winTitle === savedTitle;
  return winTitle === ("Gemini - " + savedTitle) || winTitle.endsWith(savedTitle);
}}

async function waitUntil(pred, maxMs = 1200, stepMs = 50, maxDepth = 16, maxEls = 450, query = null) {{
  const deadline = Date.now() + maxMs;
  let lastSt = null;
  while (Date.now() <= deadline) {{
    await cua.sleep(stepMs);
    lastSt = await getEls(maxDepth, maxEls, query);
    const curEls = lastSt.elements || [];
    if (pred(curEls)) return lastSt;
  }}
  return lastSt || await getEls(maxDepth, maxEls, query);
}}

let st = await getEls();
let els = st.elements || [];
let inputTa = findInputArea(els);
let convs = findSidebarConvs(els);
const initialSidebarOpen = !!findBy(els, {{roles: ["AXButton"], labels: ui.new_chat_labels}}) || els.some(e => e.role === "AXOutline") || convs.length > 0;

function isSidebarOpenNow(curEls) {{
  return !!findBy(curEls, {{roles: ["AXButton"], labels: ui.new_chat_labels}}) || curEls.some(e => e.role === "AXOutline") || findSidebarConvs(curEls).length > 0;
}}

async function ensureSidebarOpen() {{
  if (isSidebarOpenNow(els)) return;
  const sbToggle = findBy(els, {{roles: ["AXButton"], ids: ui.sidebar_toggle_ids, labels: ui.sidebar_toggle_labels}});
  if (!sbToggle) throw new Error("UI_ELEMENT_MISSING");
  await cua.call("click", {{pid, window_id: wid, element_token: sbToggle.element_token, delivery_mode: "background", post_action_wait: "none"}});
  st = await waitUntil(cur => isSidebarOpenNow(cur), 1200, 50);
  els = st.elements || [];
}}

async function restoreSidebarIfNeeded() {{
  if (initialSidebarOpen || !isSidebarOpenNow(els)) return;
  const sbToggle = findBy(els, {{roles: ["AXButton"], ids: ui.sidebar_toggle_ids, labels: ui.sidebar_toggle_labels}});
  if (sbToggle) {{
    await cua.call("click", {{pid, window_id: wid, element_token: sbToggle.element_token, delivery_mode: "background", post_action_wait: "none"}});
    st = await waitUntil(cur => !isSidebarOpenNow(cur), 900, 50);
    els = st.elements || [];
  }}
}}

async function openNewChat() {{
  await ensureSidebarOpen();
  const newChatBtn = findBy(els, {{roles: ["AXButton"], labels: ui.new_chat_labels}});
  if (!newChatBtn) throw new Error("NEW_CHAT_BTN_MISSING");
  await cua.call("click", {{pid, window_id: wid, element_token: newChatBtn.element_token, delivery_mode: "background", post_action_wait: "none"}});
  st = await waitUntil(cur => !cur.some(isCopyBtn) && !!findInputArea(cur), 1200, 50);
  els = st.elements || [];
  await restoreSidebarIfNeeded();
}}

let startedNewChat = false;
let switchedSession = false;
let sessionResetReason = "";

const winEl0 = els.find(e => e.role === "AXWindow");
const winTitle0 = winEl0 ? String(winEl0.title || winEl0.label || "") : "";
const selectedConv0 = convs.find(c => c.selected);
const currentConvId0 = selectedConv0 ? selectedConv0.convId : "";
let hasTaskUi = detectTaskUi(els, inputTa);

async function clickSidebarConv(targetConv) {{
  const parentRow = els.find(e => e.element_index === targetConv.el.parent_index && e.role === "AXRow");
  if (parentRow) {{
    try {{
      await cua.call("click", {{pid, window_id: wid, element_token: parentRow.element_token, delivery_mode: "background", post_action_wait: "none"}});
    }} catch (err) {{}}
    st = await waitUntil(cur => findSidebarConvs(cur).some(c => c.convId === targetConv.convId && c.selected), 1200, 50);
    els = st.elements || [];
    if (findSidebarConvs(els).some(c => c.convId === targetConv.convId && c.selected)) return;
  }}
  const targetConv2 = findSidebarConvs(els).find(c => c.convId === targetConv.convId);
  if (targetConv2) {{
    try {{
      await cua.call("click", {{pid, window_id: wid, element_token: targetConv2.el.element_token, delivery_mode: "background", post_action_wait: "none"}});
    }} catch (err) {{}}
    st = await waitUntil(cur => findSidebarConvs(cur).some(c => c.convId === targetConv.convId && c.selected), 1200, 50);
    els = st.elements || [];
    if (findSidebarConvs(els).some(c => c.convId === targetConv.convId && c.selected)) return;
  }}
  throw new Error("SESSION_SWITCH_FAILED");
}}

if (forceNewChat || !boundConvId) {{
  await openNewChat();
  startedNewChat = true;
  sessionResetReason = forceNewChat ? "explicit_new_chat" : "first_session_bind";
}} else if (currentConvId0 === boundConvId && !hasTaskUi) {{
  switchedSession = false;
}} else if (!convs.length && windowMatchesTitle(winTitle0, boundTitle) && !hasTaskUi) {{
  switchedSession = false;
}} else {{
  await ensureSidebarOpen();
  convs = findSidebarConvs(els);
  const targetConv = convs.find(c => c.convId === boundConvId);
  if (targetConv) {{
    if (!targetConv.selected) {{
      await clickSidebarConv(targetConv);
      switchedSession = true;
    }}
    st = await getEls();
    els = st.elements || [];
    await restoreSidebarIfNeeded();
    inputTa = findInputArea(els);
    hasTaskUi = detectTaskUi(els, inputTa);
    if (hasTaskUi) {{
      await openNewChat();
      startedNewChat = true;
      switchedSession = false;
      sessionResetReason = "bound_was_task_ui";
    }}
  }} else {{
    await openNewChat();
    startedNewChat = true;
    sessionResetReason = "bound_conversation_not_found";
  }}
}}

const askBtn = findBy(els, {{roles: ["AXButton"], ids: ui.ask_mode_ids, labels: ui.ask_mode_labels}});
if (askBtn && askBtn.selected !== true) {{
  await cua.call("click", {{pid, window_id: wid, element_token: askBtn.element_token, delivery_mode: "background", post_action_wait: "none"}});
  st = await waitUntil(cur => {{
    const ab = findBy(cur, {{roles: ["AXButton"], ids: ui.ask_mode_ids, labels: ui.ask_mode_labels}});
    return ab ? ab.selected === true : true;
  }}, 800, 50);
  els = st.elements || [];
}}

let modelBtn = findBy(els, {{roles: ["AXButton"], ids: ui.model_btn_ids}});
let activeModel = modelBtn ? String(modelBtn.label || "") : "";
const matchesModel = (label, patterns) => {{
  const low = String(label || "").toLowerCase();
  return patterns.some(pat => low.includes(String(pat).toLowerCase()));
}};
if (targetModelPatterns.length > 0 && modelBtn && !matchesModel(activeModel, targetModelPatterns)) {{
  // Strictly background-only model cycling; never steal foreground focus.
  for (let attempt = 0; attempt < 5; attempt++) {{
    await cua.call("hotkey", {{keys: ["shift", "cmd", "]"], pid, window_id: wid, delivery_mode: "background"}});
    await cua.sleep(150);
    st = await getEls();
    els = st.elements || [];
    modelBtn = findBy(els, {{roles: ["AXButton"], ids: ui.model_btn_ids}});
    activeModel = modelBtn ? String(modelBtn.label || "") : "";
    if (matchesModel(activeModel, targetModelPatterns)) break;
  }}
}}

const beforeCopyCount = els.filter(isCopyBtn).length;
inputTa = findInputArea(els);
if (!inputTa) throw new Error("TEXTAREA_MISSING");

await cua.call("type_text", {{pid, window_id: wid, element_token: inputTa.element_token, text: prompt, delivery_mode: "background", post_action_wait: "none"}});

const sendQuery = ui.send_btn_ids.concat(ui.send_btn_labels).concat(["AXWindow"]).join("|");
st = await waitUntil(cur => !!findBy(cur, {{roles: ["AXButton"], ids: ui.send_btn_ids, labels: ui.send_btn_labels}}), 1200, 50, 16, 250, sendQuery);
els = st.elements || [];
let sendBtn = findBy(els, {{roles: ["AXButton"], ids: ui.send_btn_ids, labels: ui.send_btn_labels}});
if (!sendBtn) {{
  st = await getEls(16, 450);
  els = st.elements || [];
  sendBtn = findBy(els, {{roles: ["AXButton"], ids: ui.send_btn_ids, labels: ui.send_btn_labels}});
}}
if (!sendBtn) throw new Error("SEND_BTN_MISSING");
await cua.call("click", {{pid, window_id: wid, element_token: sendBtn.element_token, delivery_mode: "background", post_action_wait: "none"}});
const dispatchMs = Date.now() - t0;

const winEl = els.find(e => e.role === "AXWindow");
const windowTitle = winEl ? String(winEl.title || winEl.label || "") : "";
const finalSelected = findSidebarConvs(els).find(c => c.selected);

return {{
  dispatch_ms: dispatchMs,
  before_copy_count: beforeCopyCount,
  started_new_chat: startedNewChat,
  switched_session: switchedSession,
  session_reset_reason: sessionResetReason,
  active_model: activeModel,
  window_title: windowTitle,
  current_conversation_id: finalSelected ? finalSelected.convId : (switchedSession || !startedNewChat ? boundConvId : ""),
  sidebar_was_open: initialSidebarOpen
}};
"""


class ChatStreamEngine:
    """High-speed streaming Chat engine backed by PersistentCuaClient + TokenBucketLimiter."""

    def __init__(
        self,
        cua: Optional[PersistentCuaClient] = None,
        *,
        rate_limiter: Optional[TokenBucketLimiter] = None,
        context_tracker: Optional[IncrementalContextTracker] = None,
        auto_launch: bool = True,
    ) -> None:
        self.cua = cua or PersistentCuaClient()
        self.rate_limiter = rate_limiter or TokenBucketLimiter()
        self.context_tracker = context_tracker or IncrementalContextTracker()
        self.auto_launch = auto_launch
        self._capture_locks_guard = threading.Lock()
        self._capture_locks: Dict[str, threading.Lock] = {}

    def _get_capture_lock(self, session_key: str) -> threading.Lock:
        with self._capture_locks_guard:
            lk = self._capture_locks.get(session_key)
            if lk is None:
                lk = threading.Lock()
                self._capture_locks[session_key] = lk
            return lk

    def _capture_conversation_async(
        self,
        *,
        session_key: str,
        pid: int,
        window_id: int,
        job_id: str,
        fallback_title: str,
        started_new_chat: bool,
        pending_ctx: Optional[Dict[str, Any]] = None,
    ) -> None:
        lock = self._get_capture_lock(session_key)

        def _worker() -> None:
            with lock:
                try:
                    st = self.cua.get_elements(pid, window_id, max_depth=14, max_elements=350, timeout_ms=4000)
                    els = st.get("elements") or []
                    conv_id, conv_title = _find_selected_sidebar_conv(els)
                    if not conv_id:
                        sb_btn = next(
                            (
                                e
                                for e in els
                                if e.get("role") == "AXButton"
                                and (
                                    str(e.get("automation_id") or e.get("identifier") or "") in UI_ADAPTER["sidebar_toggle_ids"]
                                    or str(e.get("label") or "") in UI_ADAPTER["sidebar_toggle_labels"]
                                )
                            ),
                            None,
                        )
                        if sb_btn:
                            self.cua.call(
                                "click",
                                {
                                    "pid": pid,
                                    "window_id": window_id,
                                    "element_token": sb_btn["element_token"],
                                    "delivery_mode": "background",
                                    "post_action_wait": "none",
                                },
                            )
                            time.sleep(0.25)
                            st2 = self.cua.get_elements(pid, window_id, max_depth=14, max_elements=350, timeout_ms=4000)
                            els2 = st2.get("elements") or []
                            conv_id, conv_title = _find_selected_sidebar_conv(els2)
                            sb_btn2 = next(
                                (
                                    e
                                    for e in els2
                                    if e.get("role") == "AXButton"
                                    and (
                                        str(e.get("automation_id") or e.get("identifier") or "") in UI_ADAPTER["sidebar_toggle_ids"]
                                        or str(e.get("label") or "") in UI_ADAPTER["sidebar_toggle_labels"]
                                    )
                                ),
                                None,
                            )
                            if sb_btn2:
                                self.cua.call(
                                    "click",
                                    {
                                        "pid": pid,
                                        "window_id": window_id,
                                        "element_token": sb_btn2["element_token"],
                                        "delivery_mode": "background",
                                        "post_action_wait": "none",
                                    },
                                )
                    if conv_id or fallback_title:
                        binding_saved = upsert_session_binding(
                            session_key,
                            conversation_id=conv_id,
                            title=conv_title or fallback_title,
                            job_id=job_id,
                            reset_turns=started_new_chat,
                        )
                        if pending_ctx and binding_saved.get("conversation_id"):
                            self.context_tracker.commit(
                                session_key,
                                str(binding_saved["conversation_id"]),
                                pending_ctx,
                            )
                except Exception:
                    pass

        t = threading.Thread(target=_worker, name=f"gapp-conv-capture-{job_id}", daemon=True)
        t.start()

    def _try_stop_background(self, pid: int, window_id: int) -> None:
        try:
            st = self.cua.get_elements(
                pid,
                window_id,
                max_depth=16,
                max_elements=150,
                timeout_ms=2000,
                query="|".join(list(STOP_BTN_IDS) + list(STOP_BTN_LABELS)),
            )
            stop_btn = next((e for e in (st.get("elements") or []) if _is_stop_button(e)), None)
            if stop_btn:
                self.cua.call(
                    "click",
                    {
                        "pid": pid,
                        "window_id": window_id,
                        "element_token": stop_btn["element_token"],
                        "delivery_mode": "background",
                        "post_action_wait": "none",
                    },
                )
        except Exception:
            pass

    def stream_chat(
        self,
        *,
        prompt: str,
        new_chat: bool = False,
        session_key: Optional[str] = None,
        context_paths: Optional[List[str]] = None,
        max_context_bytes: int = DEFAULT_MAX_CONTEXT_BYTES,
        incremental_context: bool = True,
        model: Optional[str] = None,
        caller: str = "gappd",
        timeout_sec: float = 180.0,
        poll_interval_sec: float = 0.35,
        cancel_event: Optional[threading.Event] = None,
    ) -> Generator[Dict[str, Any], None, None]:
        t_start = time.time()
        job_id = make_job_id()
        effective_session_key = (session_key or "").strip() or f"{caller}:default"

        # Wait briefly if a background conversation_id capture from the prior turn is still finishing.
        cap_lock = self._get_capture_lock(effective_session_key)
        with cap_lock:
            binding = None if new_chat else get_session_binding(effective_session_key)

        bound_conv_id = str((binding or {}).get("conversation_id") or "").strip() or None
        bound_title = str((binding or {}).get("title") or "").strip() or None

        final_prompt, context_summary, pending_ctx = self.context_tracker.compose(
            prompt,
            context_paths,
            session_key=effective_session_key,
            conversation_id=bound_conv_id,
            max_context_bytes=max_context_bytes,
            new_chat=bool(new_chat),
            incremental=incremental_context,
        )

        waited_rate_sec = self.rate_limiter.acquire(cancel_event=cancel_event)
        target_patterns = resolve_model_target(model)

        try:
            pid, window_id, _ = self.cua.find_gemini_window(auto_launch=self.auto_launch)
        except DelegateError:
            self.cua.invalidate_window_cache()
            raise

        def _run_dispatch(cur_pid: int, cur_wid: int) -> Dict[str, Any]:
            script = _build_fast_dispatch_js(
                cur_pid,
                cur_wid,
                final_prompt,
                force_new_chat=bool(new_chat),
                target_model_patterns=target_patterns,
                bound_conversation_id=bound_conv_id,
                bound_title=bound_title,
            )
            return self.cua.call("run_script", {"script": script, "timeout_ms": 30000, "max_calls": 140}, timeout=35.0)

        with dispatch_lock():
            try:
                res = _run_dispatch(pid, window_id)
            except DelegateError as exc:
                # Only refresh window & retry if failure happened before message send (e.g. stale window cache).
                if "window" in str(exc).lower() or "SEND_BTN_MISSING" in str(exc) or "UI_ELEMENT_MISSING" in str(exc):
                    self.cua.invalidate_window_cache()
                    try:
                        pid, window_id, _ = self.cua.find_gemini_window(force_refresh=True, auto_launch=self.auto_launch)
                    except DelegateError:
                        pass
                exc.details["retryable"] = False
                raise

        val = res.get("value") if isinstance(res, dict) else None
        if not isinstance(val, dict):
            raise DelegateError(
                f"Unexpected run_script response during chat dispatch: {str(res)[:300]}",
                code="CHAT_DISPATCH_FAILED",
                details={"retryable": False},
            )

        effective_bound_id = "" if val.get("started_new_chat") else str(val.get("current_conversation_id") or bound_conv_id or "")
        before_copy_count = int(val.get("before_copy_count", 0))
        target_copies = before_copy_count + 1

        meta: Dict[str, Any] = {
            "job_id": job_id,
            "mode": "chat",
            "status": "running",
            "caller": caller,
            "session_key": effective_session_key,
            "bound_conversation_id": effective_bound_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "created_ts": t_start,
            "pid": pid,
            "window_id": window_id,
            "dispatch_ms": val.get("dispatch_ms"),
            "rate_wait_ms": round(waited_rate_sec * 1000.0, 1),
            "before_copy_count": before_copy_count,
            "started_new_chat": bool(val.get("started_new_chat", False)),
            "switched_session": bool(val.get("switched_session", False)),
            "session_reset_reason": str(val.get("session_reset_reason") or ""),
            "active_model": val.get("active_model", ""),
            "window_title": val.get("window_title", ""),
            "context_summary": context_summary,
            "retryable": False,
        }
        save_job(meta)

        yield {
            "type": "dispatched",
            "job_id": job_id,
            "session_key": effective_session_key,
            "dispatch_ms": meta["dispatch_ms"],
            "active_model": meta["active_model"],
        }

        tracker = MonotonicStreamTracker()
        deadline = time.monotonic() + max(5.0, float(timeout_sec))
        poll_idx = 0
        ttft_sec: Optional[float] = None
        last_reply_sig: Tuple[int, str] = (0, "")

        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                self._try_stop_background(pid, window_id)
                meta["status"] = "cancelled"
                meta["elapsed_sec"] = round(time.time() - t_start, 2)
                save_job(meta)
                yield {"type": "error", "code": "CANCELLED", "message": "Client disconnected.", "retryable": False}
                return

            time.sleep(max(0.15, float(poll_interval_sec)))
            poll_idx += 1

            st = self.cua.get_elements(pid, window_id, max_depth=22, max_elements=1500, timeout_ms=4500)
            els = st.get("elements") or []
            obs = st.get("observations") or []

            has_stop = any(_is_stop_button(el) for el in els)
            copy_count = sum(1 for el in els if _is_copy_button(el))

            if copy_count >= target_copies or has_stop:
                cur_text = _extract_streaming_reply(els, obs, target_copies)
                delta = tracker.feed(cur_text)
                if delta:
                    if ttft_sec is None:
                        ttft_sec = round(time.time() - t_start, 2)
                    yield {"type": "delta", "text": delta}

            if has_stop:
                continue

            if copy_count >= target_copies:
                # Slim verification: confirm stop_button stays gone and reply stabilizes across a 180ms check.
                reply1 = _extract_latest_chat_reply(els, obs)
                sig1 = (len(reply1), reply1[-120:])
                time.sleep(0.18)
                if cancel_event is not None and cancel_event.is_set():
                    meta["status"] = "cancelled"
                    save_job(meta)
                    yield {"type": "error", "code": "CANCELLED", "message": "Client disconnected.", "retryable": False}
                    return

                st2 = self.cua.get_elements(pid, window_id, max_depth=22, max_elements=1500, timeout_ms=4500)
                els2 = st2.get("elements") or []
                obs2 = st2.get("observations") or []
                still_stop = any(_is_stop_button(el) for el in els2)
                copy_count2 = sum(1 for el in els2 if _is_copy_button(el))
                reply2 = _extract_latest_chat_reply(els2, obs2)
                sig2 = (len(reply2), reply2[-120:])

                if still_stop:
                    delta = tracker.feed(reply2)
                    if delta:
                        if ttft_sec is None:
                            ttft_sec = round(time.time() - t_start, 2)
                        yield {"type": "delta", "text": delta}
                    continue

                if copy_count2 >= target_copies and sig2[0] > 0 and (sig1 == sig2 or sig2 == last_reply_sig):
                    tail_delta, rewritten = tracker.finalize(reply2)
                    if tail_delta and not rewritten:
                        if ttft_sec is None:
                            ttft_sec = round(time.time() - t_start, 2)
                        yield {"type": "delta", "text": tail_delta}
                    elif rewritten and reply2:
                        if ttft_sec is None:
                            ttft_sec = round(time.time() - t_start, 2)
                        yield {"type": "delta", "text": f"\n\n{reply2}"}

                    now_ts = time.time()
                    _write_chat_state(now_ts)

                    conv_id, conv_title = _find_selected_sidebar_conv(els2)
                    conv_id = conv_id or effective_bound_id
                    win_title = _extract_window_title(els2) or str(meta.get("window_title") or "")

                    if conv_id:
                        binding_saved = upsert_session_binding(
                            effective_session_key,
                            conversation_id=conv_id,
                            title=conv_title or win_title,
                            job_id=job_id,
                            reset_turns=bool(meta.get("started_new_chat")),
                        )
                        meta["conversation_id"] = binding_saved.get("conversation_id", "")
                        meta["turn_count"] = binding_saved.get("turns", 1)
                        self.context_tracker.commit(effective_session_key, conv_id, pending_ctx)
                    else:
                        # Async sidebar capture so the user receives the answer immediately.
                        meta["conversation_id"] = ""
                        self._capture_conversation_async(
                            session_key=effective_session_key,
                            pid=pid,
                            window_id=window_id,
                            job_id=job_id,
                            fallback_title=win_title,
                            started_new_chat=bool(meta.get("started_new_chat")),
                            pending_ctx=pending_ctx,
                        )

                    meta["status"] = "completed"
                    meta["final_state"] = "DONE"
                    meta["completed_at"] = datetime.now(timezone.utc).isoformat()
                    meta["elapsed_sec"] = round(now_ts - t_start, 2)
                    meta["ttft_sec"] = ttft_sec if ttft_sec is not None else meta["elapsed_sec"]
                    meta["window_title"] = win_title
                    meta["content"] = reply2
                    meta["preview"] = reply2[:500]
                    save_job(meta)

                    yield {
                        "type": "done",
                        "text": reply2,
                        "tail_delta": tail_delta,
                        "rewritten": rewritten,
                        "meta": meta,
                    }
                    return

                last_reply_sig = sig2
                continue

            # Periodic quota error check (~every 2.5s while waiting)
            if poll_idx >= 6 and poll_idx % 6 == 0:
                err_txt = _find_quota_error(els)
                if err_txt:
                    now_ts = time.time()
                    guidance = (
                        "Gemini.app web/Pro quota or rate limit reached. "
                        "Do not auto-retry in a loop; switch back to your primary model or notify the user."
                    )
                    meta["status"] = "quota_limited"
                    meta["code"] = "QUOTA_LIMITED"
                    meta["final_state"] = "QUOTA_LIMITED"
                    meta["elapsed_sec"] = round(now_ts - t_start, 2)
                    meta["error"] = err_txt
                    meta["retryable"] = False
                    meta["guidance"] = guidance
                    save_job(meta)
                    yield {
                        "type": "error",
                        "code": "QUOTA_LIMITED",
                        "message": f"Gemini.app quota or rate limit detected: {err_txt}",
                        "retryable": False,
                        "details": {"job_id": job_id, "guidance": guidance},
                    }
                    return

        meta["status"] = "timeout"
        meta["elapsed_sec"] = round(time.time() - t_start, 2)
        meta["retryable"] = False
        meta["guidance"] = "Timed out waiting for Gemini.app Chat reply."
        save_job(meta)
        yield {
            "type": "error",
            "code": "TIMEOUT",
            "message": meta["guidance"],
            "retryable": False,
            "details": {"job_id": job_id},
        }
