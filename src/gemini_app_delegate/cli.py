#!/usr/bin/env python3
"""
gemini-app-delegate — Universal cross-harness bridge to macOS native Gemini.app (Task Mode).

Works from any AI coding agent or shell (Claude Code, Codex, Antigravity, Cursor,
OpenCode, shell scripts) via either:
  1. Standalone CLI:  gemini-app-delegate <doctor|folders|run|status|wait|read|jobs> ...
  2. Stdio MCP mode:  gemini-app-delegate --mcp

Key guarantees:
  - Pure background AX via `cua-driver call` (`delivery_mode="background"`, element tokens only).
    Never calls `bring_to_front`, never moves the cursor, works across macOS Spaces.
  - Exclusive `flock` lock ONLY around the ~5-8s UI dispatch window; released immediately
    after clicking submit, allowing concurrent background Gemini.app tasks from multiple agents.
  - Least-privilege folder resolution: matches the deepest pre-authorized Connected Folder
    in Gemini.app; refuses mounting `~` unless `--allow-home` is explicitly passed.
  - Git hygiene: when placing `.gemini-handoff/` inside a git repo, appends `.gemini-handoff/`
    only to `.git/info/exclude` (never mutates tracked `.gitignore`).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import __version__

CACHE_DIR = Path.home() / ".cache" / "gemini-app-delegate"
JOBS_DIR = CACHE_DIR / "jobs"
LOCK_FILE = CACHE_DIR / "dispatch.lock"
FOLDERS_CACHE_FILE = CACHE_DIR / "folders_cache.json"
CHAT_STATE_FILE = CACHE_DIR / "chat_state.json"
SESSIONS_FILE = CACHE_DIR / "sessions.json"
FOLDERS_CACHE_TTL_SEC = 600
CHAT_COOLDOWN_SEC = 2.0
TESTED_GEMINI_APP_VERSION = "1.156.8.1774"
DEFAULT_MAX_CONTEXT_BYTES = 120_000
HARD_MAX_CONTEXT_BYTES = 200_000
MAX_SINGLE_CONTEXT_FILE_BYTES = 48_000
GEMINI_APP_BUNDLE = Path("/Applications/Gemini.app")
SENTINEL_PREFIX = "<!-- GEMINI_DELEGATE_DONE:"
SENTINEL_SUFFIX = " -->"

# Centralized UI adapter & selectors (verified on Gemini.app 1.156.8.1774)
UI_ADAPTER: Dict[str, Any] = {
    "tested_version": TESTED_GEMINI_APP_VERSION,
    "conversation_id_prefix": "sidebar.conversation.",
    "sidebar_toggle_ids": ["sidebar_toggle"],
    "sidebar_toggle_labels": ["打开/关闭边栏", "Toggle Sidebar", "Show Sidebar", "Hide Sidebar"],
    "new_chat_labels": ["发起新对话", "New chat", "New Chat"],
    "task_mode_ids": ["chat-input-mode-assign"],
    "task_mode_labels": ["任务", "Task", "Tasks"],
    "ask_mode_ids": ["chat-input-mode-ask"],
    "ask_mode_labels": ["对话", "Ask", "Chat"],
    "folder_btn_labels": ["文件夹", "Folders", "Connected folders", "Folder"],
    "send_btn_ids": ["send_button"],
    "send_btn_labels": ["提交", "发送", "Submit", "Send"],
    "stop_btn_ids": ["stop_button"],
    "stop_btn_labels": ["停止回答", "Stop", "Stop responding"],
    "remove_btn_labels": ["移除", "Remove"],
    "search_folder_labels": ["搜索文件夹", "Search folders", "Search folder"],
    "model_btn_ids": ["tab_stop_model_selector"],
    "copy_btn_ids": ["copy-button"],
    "copy_btn_labels": ["复制回答", "Copy response", "Copy"],
    "input_textarea_labels": ["问问 Gemini", "Ask Gemini", "分配任务", "接下来做什么？"],
    "task_input_labels": ["分配任务", "接下来做什么？"],
    "task_ui_ids": ["floating_work_pane_button"],
    "task_ui_labels": ["文件夹", "Folders", "移除", "Remove"],
    "disclaimer_prefixes": ["Gemini 是一款 AI 工具", "Gemini can make mistakes"],
    "quota_error_patterns": [
        "已达到使用上限",
        "达到使用上限",
        "使用量上限",
        "额度已用完",
        "请求过于频繁",
        "达到限额",
        "稍后再试",
        "reached your limit",
        "usage limit",
        "rate limit",
        "too many requests",
        "quota exceeded",
        "try again later",
    ],
}

SIDEBAR_TOGGLE_IDS = tuple(UI_ADAPTER["sidebar_toggle_ids"])
SIDEBAR_TOGGLE_LABELS = tuple(UI_ADAPTER["sidebar_toggle_labels"])
NEW_CHAT_LABELS = tuple(UI_ADAPTER["new_chat_labels"])
TASK_MODE_IDS = tuple(UI_ADAPTER["task_mode_ids"])
TASK_MODE_LABELS = tuple(UI_ADAPTER["task_mode_labels"])
ASK_MODE_IDS = tuple(UI_ADAPTER["ask_mode_ids"])
ASK_MODE_LABELS = tuple(UI_ADAPTER["ask_mode_labels"])
FOLDER_BTN_LABELS = tuple(UI_ADAPTER["folder_btn_labels"])
SEND_BTN_IDS = tuple(UI_ADAPTER["send_btn_ids"])
SEND_BTN_LABELS = tuple(UI_ADAPTER["send_btn_labels"])
STOP_BTN_IDS = tuple(UI_ADAPTER["stop_btn_ids"])
STOP_BTN_LABELS = tuple(UI_ADAPTER["stop_btn_labels"])
REMOVE_BTN_LABELS = tuple(UI_ADAPTER["remove_btn_labels"])
SEARCH_FOLDER_LABELS = tuple(UI_ADAPTER["search_folder_labels"])
MODEL_BTN_IDS = tuple(UI_ADAPTER["model_btn_ids"])
COPY_BTN_IDS = tuple(UI_ADAPTER["copy_btn_ids"])
COPY_BTN_LABELS = tuple(UI_ADAPTER["copy_btn_labels"])
INPUT_TEXTAREA_LABELS = tuple(UI_ADAPTER["input_textarea_labels"])
TASK_INPUT_LABELS = tuple(UI_ADAPTER["task_input_labels"])
DISCLAIMER_PREFIXES = tuple(UI_ADAPTER["disclaimer_prefixes"])

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


class DelegateError(RuntimeError):
    """Structured operational error with machine-readable code and optional details."""

    def __init__(self, message: str, *, code: str = "DELEGATE_ERROR", details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


# ---------------------------------------------------------------------------
# Environment discovery & pure path/folder helpers
# ---------------------------------------------------------------------------


def resolve_cua_driver_bin(explicit: Optional[str] = None) -> Optional[str]:
    """Locate the `cua-driver` binary without hardcoding any username."""
    candidates: List[Optional[str]] = [
        explicit,
        os.environ.get("CUA_DRIVER_BIN"),
        shutil.which("cua-driver"),
        "/Applications/CuaDriver.app/Contents/MacOS/cua-driver",
        str(Path.home() / ".local" / "bin" / "cua-driver"),
        "/opt/homebrew/bin/cua-driver",
        "/usr/local/bin/cua-driver",
    ]
    for cand in candidates:
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return str(Path(cand))
    return None


def expand_real_path(raw: str) -> Path:
    return Path(os.path.expanduser(raw)).resolve()


def is_subpath(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def choose_default_handoff_root(authorized_folders: Optional[List[Dict[str, str]]] = None) -> Path:
    """
    Determine a zero-config default handoff directory:
      1. `$GEMINI_DELEGATE_HANDOFF_DIR` if explicitly configured
      2. First matching pre-authorized safe root in priority order:
         `~/dev`, `~/Documents`, `~/Downloads`, `~/Desktop`, or any non-home folder under `$HOME`
      3. Fallback: `~/Downloads/gemini-handoff`
    """
    env_dir = os.environ.get("GEMINI_DELEGATE_HANDOFF_DIR")
    if env_dir:
        return expand_real_path(env_dir)

    home = Path.home().resolve()
    folders = authorized_folders or []
    resolved_set = {
        expand_real_path(item["path"])
        for item in folders
        if item.get("path") and expand_real_path(item["path"]) != home
    }

    for folder_path in sorted(resolved_set, key=lambda p: len(p.parts)):
        if folder_path.name == "gemini-handoff":
            return folder_path

    for preferred in (home / "dev", home / "Documents", home / "Downloads", home / "Desktop"):
        if preferred.resolve() in resolved_set:
            return preferred.resolve() / "gemini-handoff"

    for folder_path in sorted(resolved_set, key=lambda p: len(p.parts)):
        if is_subpath(folder_path, home):
            return folder_path / "gemini-handoff"

    return (home / "Downloads" / "gemini-handoff").resolve()


def resolve_authorized_folder(
    target_path: Path,
    authorized_folders: List[Dict[str, str]],
    *,
    allow_home: bool = False,
) -> Dict[str, str]:
    """
    Pick the deepest (most specific / least-privilege) pre-authorized Connected Folder
    that contains `target_path`.

    Refuses matching the entire home directory (`~`) unless `allow_home=True`.
    """
    target = target_path.resolve()
    home = Path.home().resolve()
    candidates: List[Tuple[int, Dict[str, str]]] = []
    home_candidate: Optional[Dict[str, str]] = None

    for item in authorized_folders:
        raw_path = item.get("path") or ""
        if not raw_path:
            continue
        folder_path = expand_real_path(raw_path)
        if is_subpath(target, folder_path):
            if folder_path == home:
                home_candidate = item
            else:
                candidates.append((len(folder_path.parts), item))

    if candidates:
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        return candidates[0][1]

    if home_candidate is not None:
        if allow_home:
            return home_candidate
        raise DelegateError(
            f"Target path '{target}' only falls under home directory '~'. "
            "Refusing to mount the entire home directory by default. "
            "Place the workdir under a narrower pre-authorized folder (e.g. ~/Downloads or ~/Documents), "
            "add this folder once in Gemini.app (Task -> Folders -> Add new folder...), or pass --allow-home explicitly.",
            code="HOME_MOUNT_REFUSED",
            details={
                "target": str(target),
                "authorized_folders": [f["path"] for f in authorized_folders],
            },
        )

    raise DelegateError(
        f"Target path '{target}' is not inside any pre-authorized Connected Folder in Gemini.app. "
        "Add the folder once in Gemini.app (Task -> Folders -> Add new folder...), "
        "or choose a workdir inside one of the authorized folders.",
        code="FOLDER_NOT_AUTHORIZED",
        details={
            "target": str(target),
            "authorized_folders": [f["path"] for f in authorized_folders],
        },
    )


def ensure_git_local_exclude(workdir: Path, pattern: str = ".gemini-handoff/") -> bool:
    """
    If `workdir` is inside a git repository, ensure `pattern` is present in
    `.git/info/exclude` (never modifies tracked `.gitignore`).
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--git-dir"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return False

    if proc.returncode != 0:
        return False

    git_dir_raw = proc.stdout.strip()
    if not git_dir_raw:
        return False
    git_dir = Path(git_dir_raw)
    if not git_dir.is_absolute():
        git_dir = (workdir / git_dir).resolve()
    exclude_file = git_dir / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
    lines = [line.strip() for line in existing.splitlines()]
    if pattern.strip() in lines or pattern.rstrip("/") in lines:
        return False
    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    with exclude_file.open("a", encoding="utf-8") as fh:
        fh.write(f"{prefix}{pattern}\n")
    return True


def make_job_id() -> str:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"gem-{ts}-{secrets.token_hex(3)}"


def make_sentinel(job_id: str) -> str:
    return f"{SENTINEL_PREFIX}{job_id}{SENTINEL_SUFFIX}"


def has_sentinel(text: str, job_id: str) -> bool:
    return make_sentinel(job_id) in text


def strip_sentinel(text: str, job_id: str) -> str:
    return text.replace(make_sentinel(job_id), "").rstrip() + "\n"


def get_gemini_app_version() -> Optional[str]:
    plist_path = GEMINI_APP_BUNDLE / "Contents" / "Info.plist"
    if not plist_path.exists():
        return None
    try:
        with plist_path.open("rb") as fh:
            info = plistlib.load(fh)
        ver = info.get("CFBundleShortVersionString") or info.get("CFBundleVersion")
        return str(ver) if ver else None
    except Exception:
        return None


def detect_caller(explicit: Optional[str] = None) -> str:
    if explicit:
        return explicit
    for env_key, name in (
        ("ANTIGRAVITY_CONVERSATION_ID", "antigravity"),
        ("CODEX_THREAD_ID", "codex"),
        ("DEEPSEEK_HARNESS", "dsh"),
        ("ORCA_BOT_ID", "orca"),
        ("ORCA_SESSION_ID", "orca"),
        ("CLAUDECODE", "claude-code"),
        ("CURSOR_AGENT", "cursor"),
        ("OPENCODE", "opencode"),
    ):
        if os.environ.get(env_key):
            return name
    if any(k.startswith("DSH_") and os.environ.get(k) for k in os.environ):
        return "dsh"
    return "cli"


def detect_prompt_lang(prompt: str, lang: str = "auto") -> str:
    if lang in ("en", "zh"):
        return lang
    return "zh" if _CJK_RE.search(prompt) else "en"


def build_task_markdown(
    *,
    job_id: str,
    prompt: str,
    workdir: Path,
    result_file: Path,
    context_files: List[str],
    direct_edit: bool,
    caller: str,
    lang: str = "auto",
) -> str:
    sentinel = make_sentinel(job_id)
    resolved_lang = detect_prompt_lang(prompt, lang)

    if resolved_lang == "zh":
        ctx_block = ""
        if context_files:
            lines = "\n".join(f"- `{p}`" for p in context_files)
            ctx_block = f"\n## 参考上下文文件\n{lines}\n"
        edit_policy = (
            f"- **允许直接修改工作目录 `{workdir}` 内的目标文件**（仅限任务明确要求修改的范围，禁止修改无关文件或运行破坏性 git 命令），"
            f"并在 `{result_file}` 中汇总改了哪些文件、核心变更与验证结果。"
            if direct_edit
            else f"- **只读分析工作目录 `{workdir}`**，将全部产出直接写入 `{result_file}`（或任务明确指定的输出路径），不要修改项目既有源码。"
        )
        return f"""# Delegated Task ({job_id})

- **Job ID**: `{job_id}`
- **Caller**: `{caller}`
- **Workdir**: `{workdir}`
- **Result File**: `{result_file}`
{ctx_block}
## 任务目标

{prompt.strip()}

## 执行约束（务必严格遵守）

{edit_policy}
- **禁止停下来反问澄清**：若存在非关键细节不确定，请采用最合理的默认方案直接完成，并在报告末尾列出假设。
- **善用内置免审批能力**：可直接读写已授权目录内的本地文件，使用离线 `bash`/`python3`/`swift`/`git`（以及 Homebrew 二进制），并可直接调用内置免审批的 `google:search` / `google:browse` 联网检索。
- **禁止触发终端联网审批阻塞**：不要在终端里发起会弹人工确认卡片的 `RequiresNetworkAccess: true` 网络请求（如 `curl`/`pip install`/`npm install`/`git push`）。如果某一步必须依赖宿主浏览器登录态、完整 `xcodebuild`/Simulator、或终端出网，请把所需步骤清楚写在报告的 `## Host Agent Follow-ups` 小节中，然后立即写回结果文件。
- **完成标记（必须包含）**：在全部工作完成并写完 `{result_file}` 后，请确保 `{result_file}` 的**最后一行**严格包含以下标记：

{sentinel}
"""

    ctx_block = ""
    if context_files:
        lines = "\n".join(f"- `{p}`" for p in context_files)
        ctx_block = f"\n## Context Files\n{lines}\n"
    edit_policy = (
        f"- **Direct edits permitted inside `{workdir}`**: edit only files strictly required by the task "
        f"(never run destructive git commands or touch unrelated files), and summarize all changed files in `{result_file}`."
        if direct_edit
        else f"- **Read-only analysis of `{workdir}`**: write all deliverables to `{result_file}` "
        "(or explicitly requested output paths) without modifying existing source files."
    )
    return f"""# Delegated Task ({job_id})

- **Job ID**: `{job_id}`
- **Caller**: `{caller}`
- **Workdir**: `{workdir}`
- **Result File**: `{result_file}`
{ctx_block}
## Task Objective

{prompt.strip()}

## Execution Constraints

{edit_policy}
- **Do not pause to ask clarifying questions**: pick sensible defaults, document any assumptions at the end of the report, and complete the task end-to-end.
- **Use approval-free capabilities**: read/write local files in the connected folder(s), run offline `bash`/`python3`/`swift`/`git` (and Homebrew tools in `/opt/homebrew/bin`), and use built-in approval-free `google:search` / `google:browse` when web research is needed.
- **Avoid terminal network approval prompts**: do not run commands that require `RequiresNetworkAccess: true` (such as `curl`, `pip install`, `npm install`, or `git push`), because interactive approval cards block unattended execution. If a step requires host browser login, full `xcodebuild`/Simulator, or terminal networking, list the exact handoff steps under `## Host Agent Follow-ups` and finish writing the result file.
- **Completion sentinel (required)**: once all work is complete, ensure the **final line** of `{result_file}` contains this exact marker:

{sentinel}
"""


def build_dispatch_prompt(task_file: Path, result_file: Path, lang: str) -> str:
    if lang == "zh":
        return (
            f"请直接读取已挂载目录中的 `{task_file}`（文件 `{task_file.name}`）并严格按其中要求执行，"
            f"最终将完整结果及结尾完成标记直接写入已挂载目录中的 `{result_file}`（文件 `{result_file.name}`）。"
            "无需连接新目录，无需反问，直接执行。"
        )
    return (
        f"Read `{task_file}` (file `{task_file.name}`) in the already-mounted folder and execute all instructions directly. "
        f"Write the complete report ending with the required completion marker to `{result_file}` (file `{result_file.name}`) in the already-mounted folder. "
        "Do not request connecting a new folder and do not ask clarifying questions; proceed immediately."
    )


# ---------------------------------------------------------------------------
# cua-driver background AX client
# ---------------------------------------------------------------------------


class CuaClient:
    def __init__(self, binary: Optional[str] = None, session: Optional[str] = None):
        self.binary = resolve_cua_driver_bin(binary)
        self.session = session or f"gemini-delegate-{os.getpid()}-{secrets.token_hex(3)}"

    def _require_binary(self) -> str:
        if not self.binary:
            raise DelegateError(
                "cua-driver binary not found. Install it on macOS via:\n"
                "  brew install --cask cuadriver\n"
                "or:\n"
                "  curl -fsSL https://cua.ai/driver/install.sh | bash\n"
                "Then grant Accessibility permission via `cua-driver permissions grant`.",
                code="CUA_DRIVER_NOT_FOUND",
            )
        return self.binary

    def call(self, tool: str, args: Optional[Dict[str, Any]] = None, *, timeout: float = 25.0) -> Any:
        binary = self._require_binary()
        payload = dict(args or {})
        payload.setdefault("session", self.session)
        cmd = [binary, "call", tool, json.dumps(payload, ensure_ascii=False)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        out = proc.stdout.strip()
        err = proc.stderr.strip()
        if proc.returncode != 0:
            raise DelegateError(
                f"cua-driver call {tool} failed (rc={proc.returncode}): {err or out}",
                code="CUA_CALL_FAILED",
                details={"tool": tool, "rc": proc.returncode, "stderr": err[:500], "stdout": out[:500]},
            )
        if not out:
            return {}
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return {"raw": out}

    def find_gemini_window(self) -> Tuple[int, int, Dict[str, Any]]:
        res = self.call("list_windows", {"app": "Gemini"})
        windows = res.get("windows") if isinstance(res, dict) else None
        if not windows:
            raise DelegateError(
                "Gemini.app window not found. Open /Applications/Gemini.app so its main window exists.",
                code="GEMINI_WINDOW_NOT_FOUND",
            )
        layer0 = [w for w in windows if w.get("layer", 0) == 0]
        pool = layer0 or windows
        pool.sort(
            key=lambda w: float((w.get("bounds") or {}).get("w", 0)) * float((w.get("bounds") or {}).get("h", 0)),
            reverse=True,
        )
        win = pool[0]
        return int(win["pid"]), int(win["window_id"]), win

    def get_elements(
        self,
        pid: int,
        window_id: int,
        *,
        max_depth: int = 14,
        max_elements: int = 250,
        timeout_ms: int = 5000,
        query: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "pid": pid,
            "window_id": window_id,
            "include_accessibility_tree": True,
            "include_screenshot": False,
            "max_depth": max_depth,
            "max_elements": max_elements,
            "timeout_ms": timeout_ms,
            "tree_format": "elements",
        }
        if query:
            payload["query"] = query
        res = self.call("get_window_state", payload, timeout=max(15.0, timeout_ms / 1000.0 + 10.0))
        if not isinstance(res, dict) or "elements" not in res:
            raise DelegateError(
                f"Unexpected get_window_state response: {str(res)[:300]}",
                code="CUA_UNEXPECTED_STATE",
            )
        return res

    def click_token(
        self,
        pid: int,
        window_id: int,
        token: str,
        *,
        action: Optional[str] = None,
        allow_ax_25204: bool = False,
    ) -> Any:
        args: Dict[str, Any] = {
            "pid": pid,
            "window_id": window_id,
            "element_token": token,
            "delivery_mode": "background",
        }
        if action:
            args["action"] = action
        try:
            return self.call("click", args)
        except DelegateError as exc:
            # macOS NSMenu popups frequently return -25204 from AXPress even though the menu opened cleanly.
            if allow_ax_25204 and "-25204" in str(exc):
                return {"warning": "ax_25204_ignored"}
            raise

    def type_into(self, pid: int, window_id: int, token: str, text: str) -> Any:
        return self.call(
            "type_text",
            {
                "pid": pid,
                "window_id": window_id,
                "element_token": token,
                "text": text,
                "delivery_mode": "background",
            },
        )


# ---------------------------------------------------------------------------
# Element matchers on cua-driver structured elements JSON
# ---------------------------------------------------------------------------


def _el_texts(el: Dict[str, Any]) -> Tuple[str, str, str, str]:
    return (
        str(el.get("automation_id") or el.get("identifier") or ""),
        str(el.get("label") or ""),
        str(el.get("description") or ""),
        str(el.get("title") or ""),
    )


def find_element(
    elements: Iterable[Dict[str, Any]],
    *,
    roles: Optional[Tuple[str, ...]] = None,
    ids: Tuple[str, ...] = (),
    labels: Tuple[str, ...] = (),
    help_contains: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    has_filters = bool(ids or labels or help_contains)
    for el in elements:
        if roles and el.get("role") not in roles:
            continue
        if not has_filters:
            return el
        eid, lbl, desc, title = _el_texts(el)
        if ids and eid in ids:
            return el
        if labels and any(x in labels for x in (lbl, desc, title)):
            return el
        if help_contains and help_contains in str(el.get("help") or ""):
            return el
    return None


def find_folder_chip_button(elements: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    Find either the initial '文件夹'/'Folders' button or an already-attached folder chip button
    (which sits immediately after '移除'/'Remove').
    """
    btn = find_element(elements, roles=("AXButton",), labels=FOLDER_BTN_LABELS)
    if btn:
        return btn
    for idx, el in enumerate(elements):
        if el.get("role") == "AXButton" and any(x in REMOVE_BTN_LABELS for x in _el_texts(el)[1:]):
            if idx + 1 < len(elements) and elements[idx + 1].get("role") == "AXButton":
                return elements[idx + 1]
    return None


def parse_folder_menu_items(elements: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Extract all pre-authorized folder entries from the opened AXMenu."""
    if not find_element(elements, roles=("AXMenu",)):
        return []
    items: List[Dict[str, Any]] = []
    for el in elements:
        if el.get("role") != "AXMenuItem":
            continue
        if el.get("enabled") is False:
            continue
        val = str(el.get("value") or "").strip()
        title = str(el.get("title") or el.get("label") or "").strip()
        if not val or not (val.startswith("~") or val.startswith("/")):
            continue
        items.append(
            {
                "name": title,
                "path": val,
                "resolved_path": str(expand_real_path(val)),
                "element_token": el.get("element_token"),
            }
        )
    return items


# ---------------------------------------------------------------------------
# Lock & Job ledger persistence
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def dispatch_lock(timeout_sec: float = 60.0):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    fh = LOCK_FILE.open("a+")
    deadline = time.monotonic() + timeout_sec
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise DelegateError(
                        f"Timed out waiting {timeout_sec}s for Gemini.app dispatch lock ({LOCK_FILE}).",
                        code="LOCK_TIMEOUT",
                    )
                time.sleep(0.25)
        yield
    finally:
        if acquired:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        fh.close()


def save_job(meta: Dict[str, Any]) -> Path:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    path = JOBS_DIR / f"{meta['job_id']}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def load_job(job_id: str) -> Dict[str, Any]:
    path = JOBS_DIR / f"{job_id}.json"
    if not path.exists():
        raise DelegateError(f"Unknown job_id: {job_id}", code="JOB_NOT_FOUND")
    return json.loads(path.read_text(encoding="utf-8"))


def list_all_jobs(limit: int = 20) -> List[Dict[str, Any]]:
    if not JOBS_DIR.exists():
        return []
    files = sorted(JOBS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    out: List[Dict[str, Any]] = []
    for p in files[:limit]:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


def _read_cached_folders() -> List[Dict[str, str]]:
    if not FOLDERS_CACHE_FILE.exists():
        return []
    try:
        cached = json.loads(FOLDERS_CACHE_FILE.read_text(encoding="utf-8"))
        return cached.get("folders", [])
    except Exception:
        return []


def _write_cached_folders(clean: List[Dict[str, str]]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    FOLDERS_CACHE_FILE.write_text(
        json.dumps({"updated_at": time.time(), "folders": clean}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Core UI operations (run under short-lived dispatch_lock)
# ---------------------------------------------------------------------------


def _dismiss_open_menu_if_any(cua: CuaClient, pid: int, window_id: int) -> None:
    try:
        state = cua.get_elements(
            pid,
            window_id,
            max_depth=6,
            max_elements=80,
            timeout_ms=3000,
            query="AXMenu",
        )
        menu = find_element(state["elements"], roles=("AXMenu",))
        if menu:
            cua.click_token(pid, window_id, menu["element_token"], action="AXCancel", allow_ax_25204=True)
            time.sleep(0.3)
    except Exception:
        pass


def _prepare_new_task_view(cua: CuaClient, pid: int, window_id: int) -> Tuple[bool, List[Dict[str, Any]]]:
    """
    Open a brand-new Task Mode conversation with sidebar collapsed (~26 AX nodes).
    Returns `(sidebar_was_open, elements_after_task_mode)`.
    """
    _dismiss_open_menu_if_any(cua, pid, window_id)
    state = cua.get_elements(
        pid,
        window_id,
        max_depth=6,
        max_elements=180,
        timeout_ms=4000,
        query="打开/关闭边栏|Toggle Sidebar|Show Sidebar|Hide Sidebar|sidebar_toggle|发起新对话|New chat|New Chat|chat-input-mode-assign|AXOutline",
    )
    els = state["elements"]
    new_chat_btn = find_element(els, roles=("AXButton",), labels=NEW_CHAT_LABELS)
    sidebar_toggle = find_element(els, roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS)
    sidebar_was_open = new_chat_btn is not None or find_element(els, roles=("AXOutline",)) is not None

    if not sidebar_was_open:
        if not sidebar_toggle:
            full = cua.get_elements(pid, window_id, max_depth=12, max_elements=150, timeout_ms=4000)
            sidebar_toggle = find_element(
                full["elements"], roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS
            )
        if not sidebar_toggle:
            raise DelegateError(
                "Could not locate Gemini.app sidebar toggle button. "
                "Make sure Gemini.app is on its Gemini Chat/Task view (not Antigravity view).",
                code="UI_ELEMENT_MISSING",
            )
        cua.click_token(pid, window_id, sidebar_toggle["element_token"])
        time.sleep(0.45)
        state = cua.get_elements(
            pid,
            window_id,
            max_depth=6,
            max_elements=180,
            timeout_ms=4000,
            query="打开/关闭边栏|Toggle Sidebar|Show Sidebar|Hide Sidebar|sidebar_toggle|发起新对话|New chat|New Chat",
        )
        els = state["elements"]
        new_chat_btn = find_element(els, roles=("AXButton",), labels=NEW_CHAT_LABELS)
        sidebar_toggle = find_element(els, roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS)

    if not new_chat_btn:
        raise DelegateError(
            "Could not find 'New chat' / '发起新对话' button in Gemini.app sidebar.",
            code="NEW_CHAT_BTN_MISSING",
        )

    cua.click_token(pid, window_id, new_chat_btn["element_token"])
    time.sleep(0.45)

    if sidebar_toggle:
        st2 = cua.get_elements(
            pid,
            window_id,
            max_depth=6,
            max_elements=120,
            timeout_ms=4000,
            query="打开/关闭边栏|Toggle Sidebar|Show Sidebar|Hide Sidebar|sidebar_toggle",
        )
        sb = find_element(st2["elements"], roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS)
        if sb:
            cua.click_token(pid, window_id, sb["element_token"])
            time.sleep(0.45)

    collapsed = cua.get_elements(pid, window_id, max_depth=14, max_elements=200, timeout_ms=5000)
    c_els = collapsed["elements"]
    task_btn = find_element(c_els, roles=("AXButton",), ids=TASK_MODE_IDS, labels=TASK_MODE_LABELS)
    if not task_btn:
        raise DelegateError(
            "Could not find Task Mode button ('任务' / 'Task') on the new conversation screen. "
            "Verify your Google account & region support Gemini Mac app Task Mode.",
            code="TASK_MODE_BTN_MISSING",
        )

    if not find_folder_chip_button(c_els):
        cua.click_token(pid, window_id, task_btn["element_token"])
        time.sleep(0.45)
        collapsed = cua.get_elements(pid, window_id, max_depth=14, max_elements=200, timeout_ms=5000)
        c_els = collapsed["elements"]

    if not find_folder_chip_button(c_els):
        raise DelegateError(
            "Switched to Task Mode, but the Connected Folders button ('文件夹' / 'Folders') did not appear.",
            code="FOLDER_BTN_MISSING",
        )
    return sidebar_was_open, c_els


def _restore_sidebar(cua: CuaClient, pid: int, window_id: int, sidebar_was_open: bool) -> None:
    if not sidebar_was_open:
        return
    try:
        state = cua.get_elements(
            pid,
            window_id,
            max_depth=8,
            max_elements=120,
            timeout_ms=3000,
            query="打开/关闭边栏|Toggle Sidebar|Show Sidebar|Hide Sidebar|sidebar_toggle|发起新对话|New chat|New Chat",
        )
        els = state["elements"]
        if find_element(els, roles=("AXButton",), labels=NEW_CHAT_LABELS):
            return
        sb = find_element(els, roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS)
        if sb:
            cua.click_token(pid, window_id, sb["element_token"])
    except Exception:
        pass


@contextlib.contextmanager
def _frontmost_gemini_context(cua: CuaClient, pid: int, window_id: int):
    """Temporarily activate Gemini.app for focus-gated menus and restore the prior app on exit."""
    prev_pid: Optional[int] = None
    try:
        apps = cua.call("list_apps", {}).get("apps", [])
        prev = next((a for a in apps if a.get("active")), None)
        if prev and prev.get("pid") and int(prev["pid"]) != pid:
            prev_pid = int(prev["pid"])
    except Exception:
        prev_pid = None

    try:
        cua.call("bring_to_front", {"pid": pid, "window_id": window_id})
    except DelegateError as exc:
        if "bring_to_front_exact_window_unverified" not in str(exc):
            raise
        time.sleep(0.25)
        cua.call("bring_to_front", {"pid": pid})
    time.sleep(0.3)
    try:
        yield
    finally:
        try:
            cua.call("press_key", {"key": "escape", "pid": pid, "window_id": window_id})
        except Exception:
            pass
        _dismiss_open_menu_if_any(cua, pid, window_id)
        if prev_pid is not None:
            try:
                cua.call("bring_to_front", {"pid": prev_pid})
            except Exception:
                pass


def _find_search_folder_field(elements: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for el in elements:
        if el.get("role") != "AXTextField":
            continue
        texts = (
            str(el.get("label") or ""),
            str(el.get("placeholder") or ""),
            str(el.get("description") or ""),
        )
        if any(t in SEARCH_FOLDER_LABELS or "搜索" in t or "search" in t.lower() for t in texts):
            return el
    return None


def _get_menu_dividers(elements: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    divs = [
        el
        for el in elements
        if el.get("role") == "AXMenuItem"
        and el.get("enabled") is False
        and isinstance(el.get("frame"), dict)
        and isinstance(el.get("screenshot_frame"), dict)
    ]
    divs.sort(key=lambda e: float(e["frame"].get("y", 0)))
    return divs


def _select_folder_via_search_menu(cua: CuaClient, pid: int, window_id: int, folder_name: str) -> None:
    """Filter the searchable Connected Folders AXMenu and select the matching folder row."""
    st1 = cua.call(
        "get_window_state",
        {
            "pid": pid,
            "window_id": window_id,
            "include_accessibility_tree": True,
            "include_screenshot": True,
            "max_depth": 14,
            "max_elements": 250,
            "tree_format": "elements",
        },
        timeout=20.0,
    )
    els1 = st1.get("elements", [])
    sbox = _find_search_folder_field(els1)
    if not sbox or not isinstance(sbox.get("screenshot_frame"), dict):
        raise DelegateError(
            "Opened folder menu, but neither legacy AXMenuItems nor the search field were found.",
            code="FOLDER_MENU_EMPTY",
        )

    sf_box = sbox["screenshot_frame"]
    cua.call(
        "click",
        {
            "pid": pid,
            "window_id": window_id,
            "x": sf_box["x"] + sf_box["w"] / 2.0,
            "y": sf_box["y"] + sf_box["h"] / 2.0,
            "capture_id": st1.get("capture_id"),
            "delivery_mode": "foreground",
        },
    )
    time.sleep(0.2)
    cua.call("type_text", {"text": folder_name, "scope": "desktop", "delay_ms": 10})
    time.sleep(0.4)

    st2 = cua.call(
        "get_window_state",
        {
            "pid": pid,
            "window_id": window_id,
            "include_accessibility_tree": True,
            "include_screenshot": True,
            "max_depth": 14,
            "max_elements": 250,
            "tree_format": "elements",
        },
        timeout=20.0,
    )
    dividers = _get_menu_dividers(st2.get("elements", []))
    if len(dividers) < 2:
        raise DelegateError(
            f"Folder menu dividers missing after filtering for '{folder_name}'.",
            code="FOLDER_MENU_EMPTY",
        )

    top_f, bot_f = dividers[0]["frame"], dividers[1]["frame"]
    gap_pt = float(bot_f.get("y", 0)) - (float(top_f.get("y", 0)) + float(top_f.get("h", 0)))
    if gap_pt < 20.0:
        raise DelegateError(
            f"Folder '{folder_name}' was not found in Gemini.app's Connected Folders menu.",
            code="FOLDER_NOT_AUTHORIZED",
        )

    sf_top = dividers[0]["screenshot_frame"]
    sf_bot = dividers[1]["screenshot_frame"]
    row_x = sf_top["x"] + sf_top["w"] / 2.0
    if gap_pt <= 60.0:
        row_y = (sf_top["y"] + sf_top["h"] + sf_bot["y"]) / 2.0
    else:
        row_y = sf_top["y"] + sf_top["h"] + 17.0

    cua.call(
        "click",
        {
            "pid": pid,
            "window_id": window_id,
            "x": row_x,
            "y": row_y,
            "capture_id": st2.get("capture_id"),
            "delivery_mode": "foreground",
        },
    )
    time.sleep(0.4)


def read_authorized_folders(cua: CuaClient, *, force_refresh: bool = False) -> List[Dict[str, str]]:
    if not force_refresh and FOLDERS_CACHE_FILE.exists():
        try:
            cached = json.loads(FOLDERS_CACHE_FILE.read_text(encoding="utf-8"))
            if time.time() - float(cached.get("updated_at", 0)) < FOLDERS_CACHE_TTL_SEC:
                return cached.get("folders", [])
        except Exception:
            pass

    pid, window_id, _ = cua.find_gemini_window()
    with dispatch_lock():
        sidebar_was_open = False
        try:
            sidebar_was_open, els = _prepare_new_task_view(cua, pid, window_id)
            folder_btn = find_folder_chip_button(els)
            assert folder_btn is not None
            cua.click_token(pid, window_id, folder_btn["element_token"], allow_ax_25204=True)
            time.sleep(0.35)
            menu_state = cua.get_elements(pid, window_id, max_depth=14, max_elements=250, timeout_ms=5000)
            items = parse_folder_menu_items(menu_state["elements"])
            clean = [{"name": it["name"], "path": it["path"], "resolved_path": it["resolved_path"]} for it in items]
            if clean:
                _write_cached_folders(clean)
                return clean
            existing = _read_cached_folders()
            if existing:
                return existing
            return clean
        finally:
            _dismiss_open_menu_if_any(cua, pid, window_id)
            _restore_sidebar(cua, pid, window_id, sidebar_was_open)


def dispatch_task(
    cua: CuaClient,
    *,
    prompt: str,
    workdir: Optional[Path],
    extra_folders: List[Path],
    context_files: List[str],
    result_file: Optional[Path],
    direct_edit: bool,
    allow_home: bool,
    caller: str,
    lang: str = "auto",
) -> Dict[str, Any]:
    resolved_lang = detect_prompt_lang(prompt, lang)
    cached_folders = _read_cached_folders()
    default_root = choose_default_handoff_root(cached_folders)
    effective_workdir = workdir.resolve() if workdir else default_root
    effective_workdir.mkdir(parents=True, exist_ok=True)

    job_id = make_job_id()
    is_dedicated_handoff = (
        workdir is None
        or effective_workdir == default_root
        or effective_workdir.name == "gemini-handoff"
    )
    if is_dedicated_handoff:
        job_dir = effective_workdir
        job_dir.mkdir(parents=True, exist_ok=True)
        task_file = job_dir / f"{job_id}-task.md"
        final_result_file = result_file.resolve() if result_file else (job_dir / f"{job_id}-result.md")
    else:
        job_dir = effective_workdir / ".gemini-handoff" / job_id
        ensure_git_local_exclude(effective_workdir, ".gemini-handoff/")
        job_dir.mkdir(parents=True, exist_ok=True)
        task_file = job_dir / "task.md"
        final_result_file = result_file.resolve() if result_file else (job_dir / "result.md")
    final_result_file.parent.mkdir(parents=True, exist_ok=True)

    required_paths: List[Path] = [effective_workdir, task_file.parent, final_result_file.parent] + [
        p.resolve() for p in extra_folders
    ]

    task_md = build_task_markdown(
        job_id=job_id,
        prompt=prompt,
        workdir=effective_workdir,
        result_file=final_result_file,
        context_files=context_files,
        direct_edit=direct_edit,
        caller=caller,
        lang=resolved_lang,
    )
    task_file.write_text(task_md, encoding="utf-8")

    short_prompt = build_dispatch_prompt(task_file, final_result_file, resolved_lang)

    pid, window_id, _ = cua.find_gemini_window()
    mounted_folders: List[Dict[str, str]] = []
    window_title = ""

    with dispatch_lock():
        sidebar_was_open = False
        try:
            sidebar_was_open, els = _prepare_new_task_view(cua, pid, window_id)

            known_folders = _read_cached_folders()
            live_items: List[Dict[str, Any]] = []
            if not known_folders:
                folder_btn = find_folder_chip_button(els)
                assert folder_btn is not None
                cua.click_token(pid, window_id, folder_btn["element_token"], allow_ax_25204=True)
                time.sleep(0.35)
                menu_state = cua.get_elements(pid, window_id, max_depth=14, max_elements=250, timeout_ms=5000)
                live_items = parse_folder_menu_items(menu_state["elements"])

            if live_items:
                _write_cached_folders(
                    [{"name": it["name"], "path": it["path"], "resolved_path": it["resolved_path"]} for it in live_items]
                )

                unique_needed: List[Dict[str, Any]] = []
                seen_resolved: set[str] = set()
                for rp in required_paths:
                    matched = resolve_authorized_folder(rp, live_items, allow_home=allow_home)
                    if matched["resolved_path"] not in seen_resolved:
                        seen_resolved.add(matched["resolved_path"])
                        unique_needed.append(matched)

                first = unique_needed[0]
                cua.click_token(pid, window_id, first["element_token"])
                mounted_folders.append({"name": first["name"], "path": first["path"], "resolved_path": first["resolved_path"]})
                time.sleep(0.4)

                for extra in unique_needed[1:]:
                    st = cua.get_elements(pid, window_id, max_depth=14, max_elements=200, timeout_ms=5000)
                    fbtn = find_folder_chip_button(st["elements"])
                    if not fbtn:
                        raise DelegateError("Lost folder chip button while attaching extra folder.", code="FOLDER_CHIP_MISSING")
                    cua.click_token(pid, window_id, fbtn["element_token"], allow_ax_25204=True)
                    time.sleep(0.35)
                    mst = cua.get_elements(pid, window_id, max_depth=14, max_elements=250, timeout_ms=5000)
                    mitems = parse_folder_menu_items(mst["elements"])
                    target_item = next((m for m in mitems if m["resolved_path"] == extra["resolved_path"]), None)
                    if not target_item:
                        raise DelegateError(f"Extra folder disappeared from menu: {extra['path']}", code="EXTRA_FOLDER_MISSING")
                    cua.click_token(pid, window_id, target_item["element_token"])
                    mounted_folders.append(
                        {"name": target_item["name"], "path": target_item["path"], "resolved_path": target_item["resolved_path"]}
                    )
                    time.sleep(0.4)
            else:
                known_folders = _read_cached_folders()
                if not known_folders:
                    raise DelegateError("Could not read Connected Folders menu items from Gemini.app.", code="FOLDER_MENU_EMPTY")

                unique_needed = []
                seen_resolved = set()
                for rp in required_paths:
                    matched = resolve_authorized_folder(rp, known_folders, allow_home=allow_home)
                    if matched["resolved_path"] not in seen_resolved:
                        seen_resolved.add(matched["resolved_path"])
                        unique_needed.append(matched)

                with _frontmost_gemini_context(cua, pid, window_id):
                    for needed in unique_needed:
                        st_cur = cua.get_elements(pid, window_id, max_depth=14, max_elements=200, timeout_ms=5000)
                        fbtn = find_folder_chip_button(st_cur["elements"])
                        if not fbtn:
                            raise DelegateError("Could not find folder chip button in Gemini.app.", code="FOLDER_CHIP_MISSING")
                        cua.click_token(pid, window_id, fbtn["element_token"], allow_ax_25204=True)
                        time.sleep(0.4)
                        folder_label = needed.get("name") or Path(needed["resolved_path"]).name
                        _select_folder_via_search_menu(cua, pid, window_id, folder_label)
                        mounted_folders.append(
                            {
                                "name": needed["name"],
                                "path": needed["path"],
                                "resolved_path": needed["resolved_path"],
                            }
                        )

            st = cua.get_elements(pid, window_id, max_depth=14, max_elements=200, timeout_ms=5000)
            textarea = find_element(st["elements"], roles=("AXTextArea",))
            if not textarea:
                raise DelegateError("Could not find Task Mode AXTextArea input box.", code="TEXTAREA_MISSING")
            cua.type_into(pid, window_id, textarea["element_token"], short_prompt)
            time.sleep(0.35)

            st_send = cua.get_elements(pid, window_id, max_depth=14, max_elements=200, timeout_ms=5000)
            send_btn = find_element(st_send["elements"], roles=("AXButton",), ids=SEND_BTN_IDS, labels=SEND_BTN_LABELS)
            if not send_btn:
                raise DelegateError("Inserted prompt, but submit button did not appear.", code="SEND_BTN_MISSING")
            cua.click_token(pid, window_id, send_btn["element_token"])
            time.sleep(1.2)

            st_after = cua.get_elements(pid, window_id, max_depth=12, max_elements=150, timeout_ms=5000)
            win_el = find_element(st_after["elements"], roles=("AXWindow",))
            window_title = str((win_el or {}).get("title") or (win_el or {}).get("label") or "")
            started = find_element(st_after["elements"], roles=("AXButton",), ids=STOP_BTN_IDS, labels=STOP_BTN_LABELS) is not None
        finally:
            _dismiss_open_menu_if_any(cua, pid, window_id)
            _restore_sidebar(cua, pid, window_id, sidebar_was_open)

    meta: Dict[str, Any] = {
        "job_id": job_id,
        "mode": "task",
        "status": "running" if started else "dispatched",
        "caller": caller,
        "lang": resolved_lang,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "created_ts": time.time(),
        "workdir": str(effective_workdir),
        "job_dir": str(job_dir),
        "task_file": str(task_file),
        "result_file": str(final_result_file),
        "mounted_folders": mounted_folders,
        "direct_edit": direct_edit,
        "window_title": window_title,
        "sentinel": make_sentinel(job_id),
    }
    save_job(meta)
    return meta


# ---------------------------------------------------------------------------
# Fast background Chat Mode (zero focus steal, zero clipboard, session-bound)
# ---------------------------------------------------------------------------

_PACK_SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    ".next",
    ".nuxt",
    ".cache",
    "target",
    ".idea",
    ".vscode",
    ".gemini-handoff",
}
_PACK_BINARY_EXTS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".bmp",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
    ".7z",
    ".rar",
    ".pyc",
    ".pyo",
    ".so",
    ".dylib",
    ".dll",
    ".exe",
    ".bin",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".mp3",
    ".mp4",
    ".mov",
    ".wav",
    ".sqlite",
    ".sqlite3",
    ".db",
    ".dmg",
    ".pkg",
}
_PACK_SENSITIVE_EXTS = {".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".crt"}
_PACK_SENSITIVE_EXACT = {".env", ".netrc", ".npmrc", ".pypirc", "id_rsa", "id_ed25519", "id_ecdsa"}
_PACK_ENV_SAFE = {".env.example", ".env.sample", ".env.template"}
_PACK_SENSITIVE_SUBSTRS = ("secret", "credential", "private_key", "token.json", "auth.json")


def _is_sensitive_filename(path: Path) -> bool:
    name = path.name.lower()
    if name in _PACK_ENV_SAFE:
        return False
    if name in _PACK_SENSITIVE_EXACT or name.startswith(".env."):
        return True
    if path.suffix.lower() in _PACK_SENSITIVE_EXTS:
        return True
    if any(sub in name for sub in _PACK_SENSITIVE_SUBSTRS):
        return True
    return False


def _is_binary_file(path: Path) -> bool:
    if path.suffix.lower() in _PACK_BINARY_EXTS:
        return True
    try:
        with path.open("rb") as fh:
            chunk = fh.read(4096)
        return b"\x00" in chunk
    except Exception:
        return True


def _collect_dir_files(root: Path) -> List[Path]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            files: List[Path] = []
            for raw_rel in proc.stdout.splitlines():
                rel = raw_rel.strip()
                if not rel:
                    continue
                cand = (root / rel).resolve()
                if any(part in _PACK_SKIP_DIRS for part in cand.parts):
                    continue
                if cand.is_file() and is_subpath(cand, root):
                    files.append(cand)
            if files:
                return sorted(set(files), key=lambda p: str(p))
    except Exception:
        pass

    walked: List[Path] = []
    for cur, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _PACK_SKIP_DIRS)
        cur_path = Path(cur)
        for fname in sorted(filenames):
            fpath = (cur_path / fname).resolve()
            if fpath.is_file():
                walked.append(fpath)
    return walked


def _fence_for_text(text: str, lang_hint: str) -> Tuple[str, str]:
    max_ticks = 2
    for m in re.finditer(r"`+", text):
        max_ticks = max(max_ticks, len(m.group(0)))
    fence = "`" * max(3, max_ticks + 1)
    return fence, lang_hint


def pack_context_paths(
    paths: List[str],
    *,
    max_bytes: int = DEFAULT_MAX_CONTEXT_BYTES,
) -> Tuple[str, Dict[str, Any]]:
    """Pack local files/directories into markdown context while skipping binaries & secrets."""
    budget = max(1024, min(int(max_bytes), HARD_MAX_CONTEXT_BYTES))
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

    blocks: List[str] = []
    included: List[Dict[str, Any]] = []
    total_bytes = 0
    truncated = False
    skipped_for_budget = 0

    for idx, (fpath, disp) in enumerate(candidates):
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

        file_truncated = False
        encoded = raw_text.encode("utf-8")
        if len(encoded) > MAX_SINGLE_CONTEXT_FILE_BYTES:
            raw_text = encoded[:MAX_SINGLE_CONTEXT_FILE_BYTES].decode("utf-8", errors="ignore") + "\n... [file truncated]"
            file_truncated = True

        lang_ext = fpath.suffix.lstrip(".").lower()
        fence, lang_tag = _fence_for_text(raw_text, lang_ext)
        block = f"### File: `{disp}`\n{fence}{lang_tag}\n{raw_text.rstrip()}\n{fence}\n"
        block_bytes = len(block.encode("utf-8"))

        if total_bytes + block_bytes > budget:
            truncated = True
            skipped_for_budget = len(candidates) - idx
            skipped.append({"path": disp, "reason": "budget_exceeded"})
            break

        blocks.append(block)
        total_bytes += block_bytes
        included.append({"path": disp, "bytes": block_bytes, "truncated": file_truncated})

    summary: Dict[str, Any] = {
        "included_files": included,
        "included_count": len(included),
        "skipped_files": skipped[:30],
        "skipped_count": len(skipped),
        "total_bytes": total_bytes,
        "max_bytes": budget,
        "truncated": truncated,
        "remaining_after_budget": skipped_for_budget,
    }
    return "\n".join(blocks).strip(), summary


def compose_chat_prompt(
    prompt: str,
    context_paths: Optional[List[str]],
    max_context_bytes: int = DEFAULT_MAX_CONTEXT_BYTES,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    clean_paths = [str(p) for p in (context_paths or []) if str(p).strip()]
    if not clean_paths:
        return prompt, None
    packed_md, summary = pack_context_paths(clean_paths, max_bytes=max_context_bytes)
    if not summary["included_files"]:
        raise DelegateError(
            "No readable non-sensitive text files found in context_paths.",
            code="CONTEXT_EMPTY",
            details=summary,
        )
    header = (
        f"[Local Context Attached ({summary['included_count']} file(s), "
        f"{summary['total_bytes']} bytes, read-only snapshot)]"
    )
    combined = f"{header}\n\n{packed_md}\n\n---\n\n{prompt.strip()}"
    return combined, summary


def _read_sessions_store() -> Dict[str, Any]:
    if not SESSIONS_FILE.exists():
        return {"version": 1, "sessions": {}}
    try:
        data = json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("sessions"), dict):
            return {"version": int(data.get("version", 1)), "sessions": data["sessions"]}
    except Exception:
        pass
    return {"version": 1, "sessions": {}}


def _write_sessions_store(data: Dict[str, Any]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SESSIONS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SESSIONS_FILE)


def get_session_binding(session_key: str) -> Optional[Dict[str, Any]]:
    store = _read_sessions_store()
    entry = store["sessions"].get(session_key)
    return dict(entry) if isinstance(entry, dict) else None


def upsert_session_binding(
    session_key: str,
    *,
    conversation_id: Optional[str],
    title: str,
    job_id: str,
    reset_turns: bool = False,
) -> Dict[str, Any]:
    store = _read_sessions_store()
    existing = store["sessions"].get(session_key)
    now_iso = datetime.now(timezone.utc).isoformat()
    if not isinstance(existing, dict):
        existing = {"created_at": now_iso, "turns": 0, "conversation_id": "", "title": ""}

    new_turns = 1 if reset_turns else int(existing.get("turns", 0)) + 1
    clean_conv_id = str(conversation_id or "").strip() or str(existing.get("conversation_id") or "").strip()
    clean_title = str(title or "").strip() or str(existing.get("title") or "").strip()
    entry: Dict[str, Any] = {
        "session_key": session_key,
        "conversation_id": clean_conv_id,
        "title": clean_title,
        "turns": new_turns,
        "created_at": existing.get("created_at", now_iso),
        "updated_at": now_iso,
        "last_job_id": job_id,
    }
    store["sessions"][session_key] = entry
    _write_sessions_store(store)
    return entry


def list_session_bindings() -> Dict[str, Any]:
    store = _read_sessions_store()
    return {"sessions_file": str(SESSIONS_FILE), "count": len(store["sessions"]), "sessions": store["sessions"]}


def _read_chat_state() -> Dict[str, Any]:
    if not CHAT_STATE_FILE.exists():
        return {"last_completed_ts": 0.0}
    try:
        data = json.loads(CHAT_STATE_FILE.read_text(encoding="utf-8"))
        return {"last_completed_ts": float(data.get("last_completed_ts", 0.0))}
    except Exception:
        return {"last_completed_ts": 0.0}


def _write_chat_state(last_completed_ts: float) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CHAT_STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps({"last_completed_ts": last_completed_ts}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(CHAT_STATE_FILE)


def _enforce_chat_cooldown() -> None:
    state = _read_chat_state()
    last_ts = float(state.get("last_completed_ts", 0.0))
    if last_ts <= 0.0:
        return
    remaining = CHAT_COOLDOWN_SEC - (time.time() - last_ts)
    if remaining > 0.0:
        time.sleep(min(remaining, CHAT_COOLDOWN_SEC))


def _is_copy_button(el: Dict[str, Any]) -> bool:
    if el.get("role") != "AXButton":
        return False
    aid = str(el.get("automation_id") or el.get("identifier") or "")
    lbl = str(el.get("label") or "")
    return aid in COPY_BTN_IDS or lbl in COPY_BTN_LABELS


def _clean_ax_reply_text(text: str) -> str:
    cleaned = text.replace("\ufffc", "")
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _extract_latest_chat_reply(
    elements: List[Dict[str, Any]],
    observations: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Extract the newest assistant reply strictly from macOS AX nodes (no clipboard)."""
    copy_indices = [idx for idx, el in enumerate(elements) if _is_copy_button(el)]
    if not copy_indices:
        return ""
    last_copy_idx = copy_indices[-1]
    prev_copy_idx = copy_indices[-2] if len(copy_indices) >= 2 else -1

    skip_ids = {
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
    skip_labels = {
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
        "Regenerate",
        "More",
        "Open",
    }

    heading_el: Optional[Dict[str, Any]] = None
    collected: List[str] = []
    for idx in range(last_copy_idx - 1, prev_copy_idx, -1):
        el = elements[idx]
        role = str(el.get("role") or "")
        aid = str(el.get("automation_id") or el.get("identifier") or "")
        lbl = str(el.get("label") or "")
        desc = str(el.get("description") or "")
        val = str(el.get("value") or "")
        frame = el.get("frame") if isinstance(el.get("frame"), dict) else {}

        if role == "AXHeading":
            heading_el = el
            break
        if aid.startswith("userMessage.") or aid.startswith("sidebar."):
            break
        if frame and float(frame.get("x", 400)) < 300:
            continue
        if role in ("AXToolbar", "AXMenuBar", "AXMenuBarItem", "AXRow"):
            continue
        if aid in skip_ids or lbl in skip_labels:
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
        collected.reverse()
        return _clean_ax_reply_text("\n\n".join(collected))

    # Fallback to observations vertically positioned between user heading and copy button
    if observations:
        min_y = float((heading_el or {}).get("frame", {}).get("y", 0.0))
        max_y = float(elements[last_copy_idx].get("frame", {}).get("y", 99999.0))
        obs_texts: List[str] = []
        for ob in observations:
            frame = ob.get("frame") if isinstance(ob.get("frame"), dict) else {}
            ox = float(frame.get("x", 0.0))
            oy = float(frame.get("y", 0.0))
            if ox < 300 or oy <= min_y or oy >= max_y:
                continue
            txt = _clean_ax_reply_text(str(ob.get("label") or ob.get("value") or ""))
            if not txt or txt == "info" or any(txt.startswith(p) for p in DISCLAIMER_PREFIXES):
                continue
            if not obs_texts or txt != obs_texts[-1]:
                obs_texts.append(txt)
        if obs_texts:
            return _clean_ax_reply_text("\n\n".join(obs_texts))

    return ""


def _build_chat_dispatch_js(
    pid: int,
    wid: int,
    prompt: str,
    *,
    force_new_chat: bool,
    target_model: Optional[str],
    bound_conversation_id: Optional[str],
    bound_title: Optional[str],
) -> str:
    payload = json.dumps(
        {
            "pid": pid,
            "wid": wid,
            "prompt": prompt,
            "forceNewChat": force_new_chat,
            "targetModel": target_model or "",
            "boundConvId": bound_conversation_id or "",
            "boundTitle": bound_title or "",
            "ui": UI_ADAPTER,
        },
        ensure_ascii=False,
    )
    return f"""
const cfg = {payload};
const {{ pid, wid, prompt, forceNewChat, targetModel, boundConvId, boundTitle, ui }} = cfg;
const t0 = Date.now();

async function getEls(maxDepth = 16, maxEls = 450, query = null) {{
  const args = {{
    pid, window_id: wid,
    include_accessibility_tree: true,
    include_screenshot: false,
    max_depth: maxDepth,
    max_elements: maxEls,
    timeout_ms: 5000,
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
  await cua.call("click", {{pid, window_id: wid, element_token: sbToggle.element_token, delivery_mode: "background"}});
  await cua.sleep(320);
  st = await getEls();
  els = st.elements || [];
}}

async function restoreSidebarIfNeeded() {{
  if (initialSidebarOpen || !isSidebarOpenNow(els)) return;
  const sbToggle = findBy(els, {{roles: ["AXButton"], ids: ui.sidebar_toggle_ids, labels: ui.sidebar_toggle_labels}});
  if (sbToggle) {{
    await cua.call("click", {{pid, window_id: wid, element_token: sbToggle.element_token, delivery_mode: "background"}});
    await cua.sleep(250);
    st = await getEls();
    els = st.elements || [];
  }}
}}

async function openNewChat() {{
  await ensureSidebarOpen();
  const newChatBtn = findBy(els, {{roles: ["AXButton"], labels: ui.new_chat_labels}});
  if (!newChatBtn) throw new Error("NEW_CHAT_BTN_MISSING");
  await cua.call("click", {{pid, window_id: wid, element_token: newChatBtn.element_token, delivery_mode: "background"}});
  await cua.sleep(350);
  st = await getEls();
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
    }} catch (err) {{
      // SwiftUI NSOutlineView keeps AXRow.selected=false while updating child AXButton.selected=true.
    }}
    await cua.sleep(400);
    st = await getEls();
    els = st.elements || [];
    if (findSidebarConvs(els).some(c => c.convId === targetConv.convId && c.selected)) {{
      return;
    }}
  }}
  const targetConv2 = findSidebarConvs(els).find(c => c.convId === targetConv.convId);
  if (targetConv2) {{
    try {{
      await cua.call("click", {{pid, window_id: wid, element_token: targetConv2.el.element_token, delivery_mode: "background"}});
    }} catch (err) {{
    }}
    await cua.sleep(400);
    st = await getEls();
    els = st.elements || [];
    if (findSidebarConvs(els).some(c => c.convId === targetConv.convId && c.selected)) {{
      return;
    }}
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
  await cua.call("click", {{pid, window_id: wid, element_token: askBtn.element_token, delivery_mode: "background"}});
  await cua.sleep(250);
  st = await getEls();
  els = st.elements || [];
}}

let modelBtn = findBy(els, {{roles: ["AXButton"], ids: ui.model_btn_ids}});
let activeModel = modelBtn ? String(modelBtn.label || "") : "";
if (targetModel && modelBtn && !activeModel.toLowerCase().includes(targetModel.toLowerCase())) {{
  for (let attempt = 0; attempt < 6; attempt++) {{
    const mode = attempt < 3 ? "background" : "foreground";
    await cua.call("hotkey", {{keys: ["shift", "cmd", "]"], pid, window_id: wid, delivery_mode: mode}});
    await cua.sleep(250);
    st = await getEls();
    els = st.elements || [];
    modelBtn = findBy(els, {{roles: ["AXButton"], ids: ui.model_btn_ids}});
    activeModel = modelBtn ? String(modelBtn.label || "") : "";
    if (activeModel.toLowerCase().includes(targetModel.toLowerCase())) break;
  }}
}}

const beforeCopyCount = els.filter(isCopyBtn).length;
inputTa = findInputArea(els);
if (!inputTa) throw new Error("TEXTAREA_MISSING");

await cua.call("type_text", {{pid, window_id: wid, element_token: inputTa.element_token, text: prompt, delivery_mode: "background"}});
await cua.sleep(250);

st = await getEls(16, 250, ui.send_btn_ids.concat(ui.send_btn_labels).concat(["AXWindow"]).join("|"));
els = st.elements || [];
let sendBtn = findBy(els, {{roles: ["AXButton"], ids: ui.send_btn_ids, labels: ui.send_btn_labels}});
if (!sendBtn) {{
  await cua.sleep(300);
  st = await getEls(16, 450);
  els = st.elements || [];
  sendBtn = findBy(els, {{roles: ["AXButton"], ids: ui.send_btn_ids, labels: ui.send_btn_labels}});
}}
if (!sendBtn) throw new Error("SEND_BTN_MISSING");
await cua.call("click", {{pid, window_id: wid, element_token: sendBtn.element_token, delivery_mode: "background"}});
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


def _build_chat_wait_js(
    pid: int,
    wid: int,
    before_copy_count: int,
    chunk_ms: int,
    *,
    need_conv_capture: bool,
) -> str:
    iters = max(1, int(chunk_ms // 250))
    cfg_json = json.dumps(
        {
            "pid": pid,
            "wid": wid,
            "targetCopies": before_copy_count + 1,
            "maxIters": iters,
            "needConvCapture": need_conv_capture,
            "ui": UI_ADAPTER,
        },
        ensure_ascii=False,
    )
    return f"""
const cfg = {cfg_json};
const {{ pid, wid, targetCopies, maxIters, needConvCapture, ui }} = cfg;
const targetQuery = ui.stop_btn_ids.concat(ui.stop_btn_labels).concat(ui.copy_btn_ids).concat(ui.copy_btn_labels).join("|");

async function getEls(maxDepth = 16, maxEls = 500, query = null) {{
  const args = {{
    pid, window_id: wid,
    include_accessibility_tree: true,
    include_screenshot: false,
    max_depth: maxDepth,
    max_elements: maxEls,
    timeout_ms: 5000,
    tree_format: "elements"
  }};
  if (query) args.query = query;
  return await cua.call("get_window_state", args);
}}

function elId(el) {{
  return String(el.automation_id || el.identifier || "");
}}

function isStopBtn(el) {{
  if (el.role !== "AXButton") return false;
  return ui.stop_btn_ids.includes(elId(el)) || ui.stop_btn_labels.includes(String(el.label || ""));
}}

function isCopyBtn(el) {{
  if (el.role !== "AXButton") return false;
  return ui.copy_btn_ids.includes(elId(el)) || ui.copy_btn_labels.includes(String(el.label || ""));
}}

function findSidebarConvs(els) {{
  const out = [];
  for (const el of els) {{
    if (el.role !== "AXButton") continue;
    const aid = elId(el);
    if (!aid.startsWith(ui.conversation_id_prefix)) continue;
    out.push({{
      convId: aid.slice(ui.conversation_id_prefix.length),
      title: String(el.label || el.title || ""),
      selected: el.selected === true
    }});
  }}
  return out;
}}

function extractReplySig(els, obs) {{
  const copyIdx = [];
  for (let idx = 0; idx < els.length; idx++) {{
    if (isCopyBtn(els[idx])) copyIdx.push(idx);
  }}
  if (!copyIdx.length) return {{ len: 0, key: "" }};
  const lastIdx = copyIdx[copyIdx.length - 1];
  const prevIdx = copyIdx.length >= 2 ? copyIdx[copyIdx.length - 2] : -1;
  const parts = [];
  for (let idx = lastIdx - 1; idx > prevIdx; idx--) {{
    const el = els[idx];
    const role = String(el.role || "");
    const aid = elId(el);
    if (role === "AXHeading" || aid.startsWith("userMessage.") || aid.startsWith("sidebar.")) break;
    if (role === "AXButton" || role === "AXToolbar" || role === "AXMenuBar" || role === "AXMenuBarItem" || role === "AXRow") continue;
    const frame = el.frame || {{}};
    if (typeof frame.x === "number" && frame.x < 300) continue;
    const t = String(el.label || el.description || el.value || "").replace(/\\ufffc/g, "").trim();
    if (!t || t === "info" || ui.disclaimer_prefixes.some(p => t.startsWith(p))) continue;
    parts.push(t);
  }}
  let joined = parts.reverse().join("\\n");
  if (!joined && obs && obs.length) {{
    joined = obs.map(o => String(o.label || o.value || "").trim()).filter(Boolean).join("\\n");
  }}
  return {{ len: joined.length, key: joined.length + ":" + joined.slice(-160) }};
}}

function findQuotaError(els) {{
  const copyIdx = [];
  for (let idx = 0; idx < els.length; idx++) {{
    if (isCopyBtn(els[idx])) copyIdx.push(idx);
  }}
  const startIdx = copyIdx.length ? copyIdx[copyIdx.length - 1] + 1 : 0;
  for (let idx = startIdx; idx < els.length; idx++) {{
    const el = els[idx];
    const role = String(el.role || "");
    const aid = elId(el);
    if (aid.startsWith("sidebar.")) continue;
    const frame = el.frame || {{}};
    if (typeof frame.x === "number" && frame.x < 300 && !["AXSheet", "AXDialog"].includes(role)) continue;
    if (ui.input_textarea_labels.includes(String(el.label || ""))) continue;
    const t = String(el.label || el.description || el.value || el.title || "").trim();
    if (!t) continue;
    const low = t.toLowerCase();
    if (ui.quota_error_patterns.some(pat => low.includes(pat.toLowerCase()))) {{
      return t.slice(0, 300);
    }}
  }}
  return "";
}}

let state = "DISPATCHING";
let stableChecks = 0;

for (let i = 0; i < maxIters; i++) {{
  await cua.sleep(250);
  const st = await getEls(18, 180, targetQuery);
  const els = st.elements || [];
  const hasStop = els.some(isStopBtn);
  const copyCount = els.filter(isCopyBtn).length;

  if (hasStop) {{
    state = "STREAMING";
    stableChecks = 0;
    continue;
  }}

  if (copyCount >= targetCopies) {{
    state = "VERIFYING_STABLE";
    const st1 = await getEls(22, 1500);
    const els1 = st1.elements || [];
    if (els1.some(isStopBtn)) {{
      state = "STREAMING";
      stableChecks = 0;
      continue;
    }}
    const sig1 = extractReplySig(els1, st1.observations || []);
    await cua.sleep(350);
    const st2 = await getEls(22, 1500);
    const els2 = st2.elements || [];
    const stillHasStop = els2.some(isStopBtn);
    const copyCount2 = els2.filter(isCopyBtn).length;
    const sig2 = extractReplySig(els2, st2.observations || []);

    if (!stillHasStop && copyCount2 >= targetCopies && sig2.len > 0 && (sig1.key === sig2.key || stableChecks >= 2)) {{
      let convs = findSidebarConvs(els2);
      let selConv = convs.find(c => c.selected);
      if (!selConv && needConvCapture) {{
        const sbBtn = els2.find(e => e.role === "AXButton" && (ui.sidebar_toggle_ids.includes(elId(e)) || ui.sidebar_toggle_labels.includes(String(e.label || ""))));
        if (sbBtn) {{
          await cua.call("click", {{pid, window_id: wid, element_token: sbBtn.element_token, delivery_mode: "background"}});
          await cua.sleep(350);
          const sbSt = await getEls(14, 300);
          const sbEls = sbSt.elements || [];
          selConv = findSidebarConvs(sbEls).find(c => c.selected);
          const sbBtn2 = sbEls.find(e => e.role === "AXButton" && (ui.sidebar_toggle_ids.includes(elId(e)) || ui.sidebar_toggle_labels.includes(String(e.label || ""))));
          if (sbBtn2) {{
            await cua.call("click", {{pid, window_id: wid, element_token: sbBtn2.element_token, delivery_mode: "background"}});
            await cua.sleep(200);
          }}
        }}
      }}
      const winEl = els2.find(e => e.role === "AXWindow");
      return {{
        done: true,
        state: "DONE",
        copy_count: copyCount2,
        window_title: winEl ? String(winEl.title || winEl.label || "") : "",
        conversation_id: selConv ? selConv.convId : "",
        conversation_title: selConv ? selConv.title : "",
        elements: els2,
        observations: st2.observations || []
      }};
    }}
    stableChecks += 1;
    continue;
  }}

  if (i >= 8 && i % 10 === 8) {{
    const stQ = await getEls(16, 400);
    const elsQ = stQ.elements || [];
    if (!elsQ.some(isStopBtn) && elsQ.filter(isCopyBtn).length < targetCopies) {{
      const errTxt = findQuotaError(elsQ);
      if (errTxt) {{
        return {{
          done: false,
          state: "QUOTA_LIMITED",
          error_code: "QUOTA_LIMITED",
          error_text: errTxt
        }};
      }}
    }}
  }}
}}
return {{ done: false, state }};
"""


def wait_for_chat_job(job_id: str, *, timeout_sec: float = 180.0) -> Dict[str, Any]:
    meta = load_job(job_id)
    if meta.get("status") == "completed" and meta.get("content") is not None:
        return meta

    cua = CuaClient()
    pid = int(meta["pid"])
    window_id = int(meta["window_id"])
    before_copy_count = int(meta.get("before_copy_count", 0))
    need_conv_capture = (not bool(meta.get("bound_conversation_id"))) or bool(meta.get("started_new_chat"))
    deadline = time.monotonic() + timeout_sec

    while time.monotonic() < deadline:
        rem_ms = int(min(45000, max(2000, (deadline - time.monotonic()) * 1000)))
        wait_script = _build_chat_wait_js(
            pid,
            window_id,
            before_copy_count,
            rem_ms,
            need_conv_capture=need_conv_capture,
        )
        res = cua.call("run_script", {"script": wait_script, "timeout_ms": rem_ms + 15000, "max_calls": 450}, timeout=rem_ms / 1000.0 + 20.0)
        val = res.get("value") if isinstance(res, dict) else None
        if isinstance(val, dict) and val.get("error_code") == "QUOTA_LIMITED":
            now_ts = time.time()
            guidance = (
                "Gemini.app web/Pro quota or rate limit reached. "
                "Do not auto-retry in a loop; switch back to your primary model (codex/dsh) or notify the user."
            )
            meta["status"] = "quota_limited"
            meta["code"] = "QUOTA_LIMITED"
            meta["final_state"] = "QUOTA_LIMITED"
            meta["elapsed_sec"] = round(now_ts - float(meta.get("created_ts", now_ts)), 2)
            meta["error"] = val.get("error_text", "")
            meta["retryable"] = False
            meta["guidance"] = guidance
            save_job(meta)
            raise DelegateError(
                f"Gemini.app quota or rate limit detected: {val.get('error_text', '')}",
                code="QUOTA_LIMITED",
                details={
                    "job_id": job_id,
                    "retryable": False,
                    "error_text": val.get("error_text", ""),
                    "guidance": guidance,
                },
            )
        if isinstance(val, dict) and val.get("done"):
            reply_text = _extract_latest_chat_reply(val.get("elements") or [], val.get("observations") or [])
            now_ts = time.time()
            _write_chat_state(now_ts)

            session_key = str(meta.get("session_key") or f"{meta.get('caller', 'cli')}:default")
            conv_id = str(val.get("conversation_id") or meta.get("bound_conversation_id") or "").strip()
            win_title = str(val.get("window_title") or meta.get("window_title") or "")
            conv_title = str(val.get("conversation_title") or win_title)
            binding = upsert_session_binding(
                session_key,
                conversation_id=conv_id,
                title=conv_title,
                job_id=job_id,
                reset_turns=bool(meta.get("started_new_chat")),
            )

            meta["status"] = "completed"
            meta["final_state"] = val.get("state", "DONE")
            meta["completed_at"] = datetime.now(timezone.utc).isoformat()
            meta["elapsed_sec"] = round(now_ts - float(meta.get("created_ts", now_ts)), 2)
            meta["session_key"] = session_key
            meta["conversation_id"] = binding.get("conversation_id", "")
            meta["turn_count"] = binding.get("turns", 1)
            meta["window_title"] = win_title
            meta["content"] = reply_text
            meta["preview"] = reply_text[:500]
            save_job(meta)
            return meta

    meta["status"] = "timeout"
    meta["elapsed_sec"] = round(time.time() - float(meta.get("created_ts", time.time())), 2)
    meta["retryable"] = False
    meta["guidance"] = "Timed out waiting for Gemini.app Chat reply. Do not auto-retry in a loop; inspect Gemini.app or report to the user."
    save_job(meta)
    return meta


def dispatch_chat(
    cua: CuaClient,
    *,
    prompt: str,
    new_chat: bool = False,
    session_key: Optional[str] = None,
    context_paths: Optional[List[str]] = None,
    max_context_bytes: int = DEFAULT_MAX_CONTEXT_BYTES,
    model: Optional[str] = None,
    caller: str = "cli",
    timeout_sec: float = 180.0,
    wait: bool = True,
) -> Dict[str, Any]:
    """Fast 100% background Chat Mode dispatch via single run_script (session-bound, zero focus steal, zero clipboard)."""
    t_start = time.time()
    job_id = make_job_id()
    effective_session_key = (session_key or "").strip() or f"{caller}:default"
    final_prompt, context_summary = compose_chat_prompt(prompt, context_paths, max_context_bytes=max_context_bytes)
    binding = None if new_chat else get_session_binding(effective_session_key)
    bound_conv_id = str((binding or {}).get("conversation_id") or "").strip() or None
    bound_title = str((binding or {}).get("title") or "").strip() or None

    pid, window_id, _ = cua.find_gemini_window()

    with dispatch_lock():
        _enforce_chat_cooldown()
        script = _build_chat_dispatch_js(
            pid,
            window_id,
            final_prompt,
            force_new_chat=bool(new_chat),
            target_model=model,
            bound_conversation_id=bound_conv_id,
            bound_title=bound_title,
        )
        try:
            res = cua.call("run_script", {"script": script, "timeout_ms": 35000, "max_calls": 120}, timeout=40.0)
        except DelegateError as exc:
            exc.details["retryable"] = False
            exc.details["guidance"] = "Chat dispatch failed. Do not auto-retry in a loop; report the error to the user."
            raise

    val = res.get("value") if isinstance(res, dict) else None
    if not isinstance(val, dict):
        raise DelegateError(
            f"Unexpected run_script response during chat dispatch: {str(res)[:300]}",
            code="CHAT_DISPATCH_FAILED",
            details={"retryable": False, "guidance": "Do not auto-retry in a loop."},
        )

    effective_bound_id = "" if val.get("started_new_chat") else str(val.get("current_conversation_id") or bound_conv_id or "")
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
        "before_copy_count": int(val.get("before_copy_count", 0)),
        "started_new_chat": bool(val.get("started_new_chat", False)),
        "switched_session": bool(val.get("switched_session", False)),
        "session_reset_reason": str(val.get("session_reset_reason") or ""),
        "active_model": val.get("active_model", ""),
        "window_title": val.get("window_title", ""),
        "context_summary": context_summary,
        "retryable": False,
    }
    save_job(meta)

    if wait:
        return wait_for_chat_job(job_id, timeout_sec=timeout_sec)
    return meta


# ---------------------------------------------------------------------------
# Lock-free status, wait, read, doctor
# ---------------------------------------------------------------------------


def inspect_job_status(job_id: str, *, check_ui: bool = False) -> Dict[str, Any]:
    meta = load_job(job_id)
    if meta.get("mode") == "chat":
        elapsed = round(time.time() - float(meta.get("created_ts", time.time())), 1)
        out = dict(meta)
        out["elapsed_sec"] = meta.get("elapsed_sec", elapsed)
        return out

    result_path = Path(meta["result_file"])
    elapsed = round(time.time() - float(meta.get("created_ts", time.time())), 1)

    exists = result_path.exists()
    size = result_path.stat().st_size if exists else 0
    mtime = result_path.stat().st_mtime if exists else 0.0
    sentinel_found = False
    preview = ""

    if exists and size > 0:
        try:
            content = result_path.read_text(encoding="utf-8", errors="replace")
            sentinel_found = has_sentinel(content, job_id)
            preview = strip_sentinel(content, job_id)[:500]
        except Exception:
            pass

    status = meta.get("status", "running")
    if sentinel_found:
        status = "completed"
    elif exists and size > 0 and (time.time() - mtime) >= 20.0:
        status = "completed_no_sentinel"

    ui_hint: Optional[str] = None
    if check_ui and status not in ("completed", "completed_no_sentinel"):
        try:
            cua = CuaClient()
            pid, window_id, _ = cua.find_gemini_window()
            st = cua.get_elements(
                pid,
                window_id,
                max_depth=6,
                max_elements=140,
                timeout_ms=3000,
                query="进行中|准备就绪|In progress|Ready|回答了|task.md|stop_button",
            )
            labels = [str(e.get("label") or "") for e in st["elements"] if e.get("label")]
            ui_hint = " | ".join(labels[:8])
        except Exception as exc:
            ui_hint = f"ui_check_error: {exc}"

    if status != meta.get("status"):
        meta["status"] = status
        if status.startswith("completed") and "completed_at" not in meta:
            meta["completed_at"] = datetime.now(timezone.utc).isoformat()
        save_job(meta)

    return {
        "job_id": job_id,
        "status": status,
        "caller": meta.get("caller"),
        "elapsed_sec": elapsed,
        "workdir": meta.get("workdir"),
        "task_file": meta.get("task_file"),
        "result_file": meta.get("result_file"),
        "mounted_folders": meta.get("mounted_folders", []),
        "result_exists": exists,
        "result_bytes": size,
        "sentinel_found": sentinel_found,
        "preview": preview,
        "ui_hint": ui_hint,
    }


def wait_for_job(job_id: str, *, timeout_sec: float = 600.0, poll_interval: float = 0.5) -> Dict[str, Any]:
    meta = load_job(job_id)
    if meta.get("mode") == "chat":
        return wait_for_chat_job(job_id, timeout_sec=timeout_sec)

    deadline = time.monotonic() + timeout_sec
    while True:
        info = inspect_job_status(job_id, check_ui=False)
        if info["status"] in ("completed", "completed_no_sentinel"):
            return info
        if time.monotonic() >= deadline:
            info = inspect_job_status(job_id, check_ui=True)
            info["status"] = "timeout"
            meta = load_job(job_id)
            meta["status"] = "timeout"
            save_job(meta)
            return info
        time.sleep(max(0.2, poll_interval))


def read_job_result(job_id: str) -> Dict[str, Any]:
    info = inspect_job_status(job_id, check_ui=False)
    if info.get("mode") == "chat":
        if info.get("content") is None:
            raise DelegateError(
                f"Chat reply not ready yet for job {job_id} (current status: {info.get('status')})",
                code="RESULT_NOT_READY",
                details=info,
            )
        return info

    result_path = Path(info["result_file"])
    if not result_path.exists():
        raise DelegateError(
            f"Result file does not exist yet for job {job_id}: {result_path} (current status: {info['status']})",
            code="RESULT_NOT_READY",
            details=info,
        )
    raw = result_path.read_text(encoding="utf-8", errors="replace")
    info["content"] = strip_sentinel(raw, job_id)
    return info


def run_contract_check(cua: CuaClient, pid: int, wid: int) -> Dict[str, Any]:
    app_version = get_gemini_app_version()
    version_matched = app_version == TESTED_GEMINI_APP_VERSION
    try:
        st = cua.get_elements(pid, wid, max_depth=16, max_elements=400, timeout_ms=5000)
        els = st.get("elements") or []
    except Exception as exc:
        return {
            "gemini_app_version": app_version,
            "tested_version": TESTED_GEMINI_APP_VERSION,
            "version_matched": version_matched,
            "checks": {},
            "ok": False,
            "error": str(exc),
        }

    checks = {
        "window": find_element(els, roles=("AXWindow",)) is not None,
        "sidebar_or_new_chat": (
            find_element(els, roles=("AXButton",), ids=SIDEBAR_TOGGLE_IDS, labels=SIDEBAR_TOGGLE_LABELS) is not None
            or find_element(els, roles=("AXButton",), labels=NEW_CHAT_LABELS) is not None
        ),
        "input_textarea": find_element(els, roles=("AXTextArea",)) is not None,
        "model_selector": find_element(els, roles=("AXButton",), ids=MODEL_BTN_IDS) is not None,
        "mode_control_or_active_chat": (
            find_element(els, roles=("AXButton",), ids=ASK_MODE_IDS, labels=ASK_MODE_LABELS) is not None
            or find_element(els, roles=("AXButton",), ids=TASK_MODE_IDS, labels=TASK_MODE_LABELS) is not None
            or any(_is_copy_button(e) for e in els)
        ),
    }
    return {
        "gemini_app_version": app_version,
        "tested_version": TESTED_GEMINI_APP_VERSION,
        "version_matched": version_matched,
        "checks": checks,
        "ok": all(checks.values()),
    }


def run_doctor(cua: CuaClient) -> Dict[str, Any]:
    next_steps: List[str] = []
    cached_folders = _read_cached_folders()
    sessions_info = list_session_bindings()
    app_version = get_gemini_app_version()
    report: Dict[str, Any] = {
        "version": __version__,
        "cua_driver_bin": cua.binary,
        "cua_driver_found": bool(cua.binary),
        "gemini_app_installed": GEMINI_APP_BUNDLE.exists(),
        "gemini_app_version": app_version,
        "tested_gemini_app_version": TESTED_GEMINI_APP_VERSION,
        "default_handoff_root": str(choose_default_handoff_root(cached_folders)),
        "jobs_dir": str(JOBS_DIR),
        "lock_file": str(LOCK_FILE),
        "sessions_file": sessions_info["sessions_file"],
        "sessions_count": sessions_info["count"],
        "gemini_window": None,
        "ui_contract": None,
        "cached_folders_count": len(cached_folders),
        "cached_folders": [f["path"] for f in cached_folders],
        "ok": False,
        "next_steps": next_steps,
    }

    if not cua.binary:
        next_steps.append("Install cua-driver: brew install --cask cuadriver  (or: curl -fsSL https://cua.ai/driver/install.sh | bash)")
        next_steps.append("Grant Accessibility permission: cua-driver permissions grant")
    if not GEMINI_APP_BUNDLE.exists():
        next_steps.append("Install the native macOS Gemini app from https://gemini.google/mac")

    if cua.binary:
        try:
            pid, wid, win = cua.find_gemini_window()
            report["gemini_window"] = {
                "pid": pid,
                "window_id": wid,
                "on_current_space": win.get("on_current_space"),
                "is_on_screen": win.get("is_on_screen"),
            }
            contract = run_contract_check(cua, pid, wid)
            report["ui_contract"] = contract
            if not contract.get("version_matched"):
                next_steps.append(
                    f"Gemini.app version ({app_version}) differs from tested UI adapter version ({TESTED_GEMINI_APP_VERSION}); verify UI contract."
                )
            if contract.get("ok"):
                report["ok"] = True
            else:
                failed = [k for k, v in (contract.get("checks") or {}).items() if not v]
                report["error"] = f"UI contract check failed: {failed or contract.get('error')}"
                next_steps.append("Switch Gemini.app to its main Chat/Task view and re-run `gemini-app-delegate doctor`.")
        except DelegateError as exc:
            report["error"] = str(exc)
            next_steps.append("Open /Applications/Gemini.app so its main window is available.")
            next_steps.append("If Accessibility permission is missing, run: cua-driver permissions grant")

    if report["ok"] and not cached_folders:
        next_steps.append("Discover your pre-authorized Connected Folders: gemini-app-delegate folders --refresh")

    return report


# ---------------------------------------------------------------------------
# Lightweight Stdio MCP Server (--mcp) — Pure Python Stdlib, JSON-RPC 2.0
# ---------------------------------------------------------------------------

MCP_TOOLS = [
    {
        "name": "gemini_app_folders",
        "description": (
            "List all pre-authorized Connected Folders in macOS Gemini.app and optionally check "
            "which least-privilege folder matches a target workdir."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workdir": {"type": "string", "description": "Optional local path to resolve against authorized folders."},
                "refresh": {"type": "boolean", "description": "Force live UI refresh of Gemini.app folder menu.", "default": False},
                "allow_home": {"type": "boolean", "description": "Allow falling back to '~' if no narrower folder matches.", "default": False},
            },
        },
    },
    {
        "name": "gemini_app_delegate",
        "description": (
            "Delegate a question or task to macOS native Gemini.app (separate Gemini App quota). "
            "When the user prefixes a request with 'gapp' for external research, Q&A, writing, or code analysis, "
            "call this tool directly instead of answering on your own (unless the user is asking purely about local files or MCP/process status). "
            "IMPORTANT: Reuse the SAME session_key across ALL turns and topic changes within a single host conversation, "
            "and keep new_chat=false unless the user explicitly asks to reset or start a brand-new Gemini chat. "
            "By default (mode='auto' without workdir/files), runs 100% silently in the background via Chat Mode "
            "with zero focus steal, zero folder dialogs, and zero clipboard usage, returning the reply directly. "
            "Pass workdir (or mode='task') only when Gemini.app needs to read/write local files via Task Mode."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["prompt"],
            "properties": {
                "prompt": {"type": "string", "description": "Question or task instructions for Gemini.app."},
                "mode": {
                    "type": "string",
                    "enum": ["auto", "chat", "task"],
                    "default": "auto",
                    "description": "Execution mode: 'auto' uses silent background Chat Mode (including when context_paths are passed) unless workdir/context_files/direct_edit are provided.",
                },
                "session_key": {
                    "type": "string",
                    "description": (
                        "Stable identifier bound to the CURRENT host conversation (DO NOT change per topic!). "
                        "Always pass the exact same session_key across all turns and topic shifts in one host chat, "
                        "or omit it to reuse '<caller>:default'."
                    ),
                },
                "new_chat": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Keep false by default so follow-ups stay in the same Gemini.app conversation even when the topic changes. "
                        "Set true ONLY when the user explicitly asks to start a brand-new or reset Gemini conversation."
                    ),
                },
                "context_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Local files or directories to pack locally (skipping binaries and secrets) and inject directly into silent Chat Mode without Task folder dialogs.",
                },
                "max_context_bytes": {
                    "type": "integer",
                    "default": DEFAULT_MAX_CONTEXT_BYTES,
                    "description": f"Maximum total UTF-8 byte budget for packed context_paths (default {DEFAULT_MAX_CONTEXT_BYTES}, hard cap {HARD_MAX_CONTEXT_BYTES}).",
                },
                "model": {
                    "type": "string",
                    "description": "Optional explicit Gemini model override (e.g. 'Neon', 'Flash'). Always omit to keep the user's currently selected model in Gemini.app.",
                },
                "workdir": {
                    "type": "string",
                    "description": "Optional local directory inside an authorized folder (triggers Task Mode).",
                },
                "extra_folders": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional extra pre-authorized folders to attach in Task Mode.",
                },
                "context_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional file paths inside workdir/attached folders for Gemini.app to read (triggers Task Mode).",
                },
                "result_file": {"type": "string", "description": "Optional explicit path for result.md in Task Mode."},
                "direct_edit": {
                    "type": "boolean",
                    "description": "If true, permits Gemini.app to edit files directly in workdir (triggers Task Mode).",
                    "default": False,
                },
                "allow_home": {"type": "boolean", "default": False},
                "caller": {"type": "string", "description": "Calling agent/harness name (e.g. claude-code, codex, antigravity, cursor)."},
                "lang": {"type": "string", "enum": ["auto", "en", "zh"], "default": "auto"},
                "wait": {
                    "type": "boolean",
                    "description": "Wait for the reply before returning (defaults to true in Chat Mode, false in Task Mode).",
                },
                "timeout_sec": {"type": "number", "default": 180},
            },
        },
    },
    {
        "name": "gemini_app_status",
        "description": "Check status of a delegated Gemini.app job (lock-free filesystem check, optional UI hint).",
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string"},
                "check_ui": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "gemini_app_wait",
        "description": "Wait until a delegated Gemini.app job completes (or times out).",
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string"},
                "timeout_sec": {"type": "number", "default": 600},
                "poll_interval": {"type": "number", "default": 0.5},
            },
        },
    },
    {
        "name": "gemini_app_read_result",
        "description": "Read the completed result.md and metadata for a delegated Gemini.app job.",
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {"job_id": {"type": "string"}},
        },
    },
    {
        "name": "gemini_app_jobs",
        "description": "List recent Gemini.app delegated jobs across all harnesses.",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 20}},
        },
    },
    {
        "name": "gemini_app_doctor",
        "description": "Diagnose cua-driver, Gemini.app window availability, and cached pre-authorized folders.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _resolve_execution_mode(
    mode: str,
    workdir: Optional[Path],
    extra_folders: List[Path],
    context_files: List[str],
    direct_edit: bool,
) -> str:
    if mode in ("chat", "task"):
        return mode
    if workdir is not None or extra_folders or context_files or direct_edit:
        return "task"
    return "chat"


def _try_daemon_chat(args: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Forward Chat Mode MCP calls to running `gappd` when available for persistent speedups."""
    import http.client
    from .service import DEFAULT_HOST, DEFAULT_PORT, probe_daemon_health

    host = DEFAULT_HOST
    port = int(os.environ.get("GAPP_PORT", DEFAULT_PORT))
    if not probe_daemon_health(host=host, port=port, timeout=0.35):
        return None

    payload = {
        "prompt": str(args["prompt"]),
        "mode": "chat",
        "new_chat": bool(args.get("new_chat", False)),
        "session_key": args.get("session_key"),
        "context_paths": list(args.get("context_paths") or []),
        "max_context_bytes": int(args.get("max_context_bytes", DEFAULT_MAX_CONTEXT_BYTES)),
        "model": args.get("model"),
        "caller": detect_caller(args.get("caller")),
        "timeout_sec": float(args.get("timeout_sec", 180)),
        "stream": False,
    }
    headers = {"Content-Type": "application/json"}
    api_key = os.environ.get("GAPP_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    conn = http.client.HTTPConnection(host, port, timeout=float(payload["timeout_sec"]) + 20.0)
    try:
        conn.request("POST", "/v1/delegate", body=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw) if raw else {}
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()

    if resp.status >= 400:
        raise DelegateError(
            str(data.get("error") or f"gappd returned HTTP {resp.status}"),
            code=str(data.get("code") or "GAPPD_ERROR"),
            details=data.get("details") if isinstance(data.get("details"), dict) else {},
        )
    return data


def _handle_mcp_tool(name: str, args: Dict[str, Any]) -> Any:
    cua = CuaClient()
    if name == "gemini_app_folders":
        folders = read_authorized_folders(cua, force_refresh=bool(args.get("refresh", False)))
        res: Dict[str, Any] = {"folders": folders}
        if args.get("workdir"):
            res["matched"] = resolve_authorized_folder(
                expand_real_path(args["workdir"]),
                folders,
                allow_home=bool(args.get("allow_home", False)),
            )
        return res

    if name == "gemini_app_delegate":
        workdir = expand_real_path(args["workdir"]) if args.get("workdir") else None
        extra = [expand_real_path(p) for p in (args.get("extra_folders") or [])]
        context_files = list(args.get("context_files") or [])
        direct_edit = bool(args.get("direct_edit", False))
        resolved_mode = _resolve_execution_mode(str(args.get("mode", "auto")), workdir, extra, context_files, direct_edit)

        if resolved_mode == "chat":
            wait_flag = bool(args["wait"]) if "wait" in args else True
            if wait_flag:
                proxied = _try_daemon_chat(args)
                if proxied is not None:
                    return proxied
            return dispatch_chat(
                cua,
                prompt=str(args["prompt"]),
                new_chat=bool(args.get("new_chat", False)),
                session_key=args.get("session_key"),
                context_paths=list(args.get("context_paths") or []),
                max_context_bytes=int(args.get("max_context_bytes", DEFAULT_MAX_CONTEXT_BYTES)),
                model=args.get("model"),
                caller=detect_caller(args.get("caller")),
                timeout_sec=float(args.get("timeout_sec", 180)),
                wait=wait_flag,
            )

        result_file = expand_real_path(args["result_file"]) if args.get("result_file") else None
        meta = dispatch_task(
            cua,
            prompt=str(args["prompt"]),
            workdir=workdir,
            extra_folders=extra,
            context_files=context_files,
            result_file=result_file,
            direct_edit=direct_edit,
            allow_home=bool(args.get("allow_home", False)),
            caller=detect_caller(args.get("caller")),
            lang=str(args.get("lang", "auto")),
        )
        if args.get("wait", False):
            return wait_for_job(meta["job_id"], timeout_sec=float(args.get("timeout_sec", 600)), poll_interval=0.5)
        return meta

    if name == "gemini_app_status":
        return inspect_job_status(str(args["job_id"]), check_ui=bool(args.get("check_ui", False)))

    if name == "gemini_app_wait":
        return wait_for_job(
            str(args["job_id"]),
            timeout_sec=float(args.get("timeout_sec", 600)),
            poll_interval=float(args.get("poll_interval", 0.5)),
        )

    if name == "gemini_app_read_result":
        return read_job_result(str(args["job_id"]))

    if name == "gemini_app_jobs":
        return {"jobs": list_all_jobs(limit=int(args.get("limit", 20)))}

    if name == "gemini_app_doctor":
        return run_doctor(cua)

    raise DelegateError(f"Unknown MCP tool: {name}", code="UNKNOWN_TOOL")


def _mcp_write(msg: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def run_mcp_server() -> int:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if method == "notifications/initialized":
            continue
        if method == "initialize":
            _mcp_write(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "gemini-app-delegate", "version": __version__},
                    },
                }
            )
            continue
        if method == "ping":
            _mcp_write({"jsonrpc": "2.0", "id": req_id, "result": {}})
            continue
        if method == "tools/list":
            _mcp_write({"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}})
            continue
        if method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            try:
                result = _handle_mcp_tool(tool_name, tool_args)
                _mcp_write(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                            "isError": False,
                        },
                    }
                )
            except Exception as exc:
                err_payload = (
                    {"error": str(exc), "code": exc.code, "details": exc.details}
                    if isinstance(exc, DelegateError)
                    else {"error": str(exc), "code": "INTERNAL_ERROR"}
                )
                _mcp_write(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False, indent=2)}],
                            "isError": True,
                        },
                    }
                )
            continue

        if req_id is not None:
            _mcp_write(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            )
    return 0


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _emit(data: Any) -> None:
    if isinstance(data, str):
        print(data)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gemini-app-delegate",
        description="Zero-focus-stealing CLI & MCP bridge to macOS native Gemini.app (Task Mode).",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--mcp", action="store_true", help="Run as a stdio JSON-RPC MCP server.")
    sub = p.add_subparsers(dest="cmd")

    p_doc = sub.add_parser("doctor", help="Check cua-driver, Gemini.app window, and folder cache.")
    p_doc.add_argument("--json", action="store_true")

    p_fol = sub.add_parser("folders", help="List pre-authorized Connected Folders in Gemini.app.")
    p_fol.add_argument("--workdir", help="Resolve which pre-authorized folder matches this path.")
    p_fol.add_argument("--refresh", action="store_true", help="Force live UI refresh from Gemini.app.")
    p_fol.add_argument("--allow-home", action="store_true", help="Allow matching '~' if no narrower folder fits.")
    p_fol.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run", help="Dispatch a question/task to Gemini.app (Chat Mode by default, Task Mode when workdir/files provided).")
    p_run.add_argument("--prompt", help="Task prompt text (use '-' to read stdin).")
    p_run.add_argument("--prompt-file", help="Path to a file containing the task prompt.")
    p_run.add_argument("--mode", choices=("auto", "chat", "task"), default="auto", help="Execution mode (default: auto).")
    p_run.add_argument("--session-key", help="Stable session/topic key bound to one Gemini.app conversation.")
    p_run.add_argument("--new-chat", action="store_true", help="Start a fresh Chat conversation instead of reusing bound session.")
    p_run.add_argument("--context-path", action="append", default=[], help="Local file/dir to pack locally into silent Chat Mode.")
    p_run.add_argument("--max-context-bytes", type=int, default=DEFAULT_MAX_CONTEXT_BYTES, help="Max total byte budget for --context-path packing.")
    p_run.add_argument("--model", help="Optional explicit target model substring (omit to keep current model).")
    p_run.add_argument("--workdir", help="Working directory inside an authorized folder (triggers Task Mode).")
    p_run.add_argument("--folder", action="append", default=[], help="Extra pre-authorized folder(s) to mount.")
    p_run.add_argument("--context-file", action="append", default=[], help="Reference file(s) for Gemini.app to read.")
    p_run.add_argument("--result-file", help="Explicit output result.md path inside an attached folder.")
    p_run.add_argument("--direct", action="store_true", help="Allow direct edits to project files inside workdir.")
    p_run.add_argument("--allow-home", action="store_true", help="Explicitly permit mounting '~' if needed.")
    p_run.add_argument("--caller", help="Calling agent/harness label (claude-code, codex, antigravity, cursor, etc.).")
    p_run.add_argument("--lang", choices=("auto", "en", "zh"), default="auto", help="Task prompt template language.")
    wait_grp = p_run.add_mutually_exclusive_group()
    wait_grp.add_argument("--wait", dest="wait", action="store_true", default=True, help="Wait for completion (default).")
    wait_grp.add_argument("--no-wait", dest="wait", action="store_false", help="Return immediately with job_id.")
    p_run.add_argument("--timeout", type=float, default=600.0, help="Wait timeout in seconds (default: 600).")
    p_run.add_argument("--poll-interval", type=float, default=0.5, help="Poll interval in seconds (default: 0.5).")
    p_run.add_argument("--json", action="store_true")

    p_st = sub.add_parser("status", help="Inspect status of a delegated job.")
    p_st.add_argument("job_id")
    p_st.add_argument("--check-ui", action="store_true", help="Also peek Gemini.app sidebar text read-only.")
    p_st.add_argument("--json", action="store_true")

    p_wt = sub.add_parser("wait", help="Wait for a previously dispatched job to finish.")
    p_wt.add_argument("job_id")
    p_wt.add_argument("--timeout", type=float, default=600.0)
    p_wt.add_argument("--poll-interval", type=float, default=0.5)
    p_wt.add_argument("--json", action="store_true")

    p_rd = sub.add_parser("read", help="Read result.md of a completed job.")
    p_rd.add_argument("job_id")
    p_rd.add_argument("--json", action="store_true")

    p_jb = sub.add_parser("jobs", help="List recent delegated jobs across all harnesses.")
    p_jb.add_argument("--limit", type=int, default=20)
    p_jb.add_argument("--json", action="store_true")

    p_ss = sub.add_parser("sessions", help="List persistent session_key -> Gemini conversation bindings.")
    p_ss.add_argument("--json", action="store_true")

    p_sv = sub.add_parser("serve", help="Run the persistent gappd HTTP/SSE gateway daemon.")
    p_sv.add_argument("--host", default="127.0.0.1")
    p_sv.add_argument("--port", type=int, default=int(os.environ.get("GAPP_PORT", 18789)))
    p_sv.add_argument("--no-auto-launch", action="store_true", help="Do not silently launch Gemini.app if closed.")

    p_svc = sub.add_parser("service", help="Manage macOS LaunchAgent auto-start for gappd.")
    svc_sub = p_svc.add_subparsers(dest="service_action", required=True)
    p_svc_in = svc_sub.add_parser("install")
    p_svc_in.add_argument("--host", default="127.0.0.1")
    p_svc_in.add_argument("--port", type=int, default=int(os.environ.get("GAPP_PORT", 18789)))
    p_svc_in.add_argument("--no-auto-launch", action="store_true")
    svc_sub.add_parser("uninstall")
    p_svc_st = svc_sub.add_parser("status")
    p_svc_st.add_argument("--host", default="127.0.0.1")
    p_svc_st.add_argument("--port", type=int, default=int(os.environ.get("GAPP_PORT", 18789)))
    p_svc_lg = svc_sub.add_parser("logs")
    p_svc_lg.add_argument("-n", "--lines", type=int, default=60)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.mcp:
        return run_mcp_server()

    if not args.cmd:
        parser.print_help()
        return 2

    if args.cmd == "serve":
        from .daemon import run_daemon_server

        return run_daemon_server(host=args.host, port=args.port, auto_launch=not args.no_auto_launch)

    if args.cmd == "service":
        from .service import install_service, service_logs, service_status, uninstall_service

        if args.service_action == "install":
            res = install_service(host=args.host, port=args.port, auto_launch=not args.no_auto_launch)
            _emit(res)
            return 0 if res.get("ok") else 1
        if args.service_action == "uninstall":
            _emit(uninstall_service())
            return 0
        if args.service_action == "status":
            _emit(service_status(host=args.host, port=args.port))
            return 0
        if args.service_action == "logs":
            res = service_logs(lines=args.lines)
            if res["stdout_tail"]:
                print("=== stdout ===\n" + res["stdout_tail"])
            if res["stderr_tail"]:
                print("=== stderr ===\n" + res["stderr_tail"])
            return 0

    cua = CuaClient()
    try:
        if args.cmd == "doctor":
            res = run_doctor(cua)
            _emit(res)
            return 0 if res.get("ok") else 1

        if args.cmd == "folders":
            folders = read_authorized_folders(cua, force_refresh=args.refresh)
            out: Dict[str, Any] = {"folders": folders}
            if args.workdir:
                out["matched"] = resolve_authorized_folder(
                    expand_real_path(args.workdir),
                    folders,
                    allow_home=args.allow_home,
                )
            _emit(out)
            return 0

        if args.cmd == "run":
            prompt_text = ""
            if args.prompt_file:
                prompt_text = Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
            elif args.prompt == "-":
                prompt_text = sys.stdin.read()
            elif args.prompt:
                prompt_text = args.prompt
            else:
                raise DelegateError("Provide --prompt, --prompt-file, or --prompt - (stdin).", code="MISSING_PROMPT")

            workdir = expand_real_path(args.workdir) if args.workdir else None
            extras = [expand_real_path(f) for f in args.folder]
            resolved_mode = _resolve_execution_mode(args.mode, workdir, extras, args.context_file, args.direct)
            if resolved_mode == "chat":
                final = dispatch_chat(
                    cua,
                    prompt=prompt_text,
                    new_chat=args.new_chat,
                    session_key=args.session_key,
                    context_paths=args.context_path,
                    max_context_bytes=args.max_context_bytes,
                    model=args.model,
                    caller=detect_caller(args.caller),
                    timeout_sec=args.timeout,
                    wait=args.wait,
                )
                _emit(final)
                return 0 if final["status"] in ("completed", "running") else 1

            res_file = expand_real_path(args.result_file) if args.result_file else None
            meta = dispatch_task(
                cua,
                prompt=prompt_text,
                workdir=workdir,
                extra_folders=extras,
                context_files=args.context_file,
                result_file=res_file,
                direct_edit=args.direct,
                allow_home=args.allow_home,
                caller=detect_caller(args.caller),
                lang=args.lang,
            )
            if not args.wait:
                _emit(meta)
                return 0
            final = wait_for_job(meta["job_id"], timeout_sec=args.timeout, poll_interval=args.poll_interval)
            _emit(final)
            return 0 if final["status"].startswith("completed") else 1

        if args.cmd == "status":
            _emit(inspect_job_status(args.job_id, check_ui=args.check_ui))
            return 0

        if args.cmd == "wait":
            final = wait_for_job(args.job_id, timeout_sec=args.timeout, poll_interval=args.poll_interval)
            _emit(final)
            return 0 if final["status"].startswith("completed") else 1

        if args.cmd == "read":
            res = read_job_result(args.job_id)
            _emit(res if args.json else res["content"])
            return 0

        if args.cmd == "jobs":
            _emit({"jobs": list_all_jobs(limit=args.limit)})
            return 0

        if args.cmd == "sessions":
            _emit(list_session_bindings())
            return 0

    except DelegateError as exc:
        err = {"ok": False, "code": exc.code, "error": str(exc), "details": exc.details}
        print(json.dumps(err, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
