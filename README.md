# gemini-app-delegate

**English** | [简体中文](README.zh-CN.md) | [Phases 1–3 Log (ZH)](docs/troubleshooting-and-evolution.md) | [Phase 4 `gappd` Gateway & Architecture (ZH)](docs/phase4-architecture-and-journey.md)

> **Fork Enhancements (v0.2.0)**: Adds **`gappd` local daemon (OpenAI-compatible `/v1/chat/completions` + SSE streaming)**, fast **`gapp` CLI** (piped stdin, interactive `gapp chat`, incremental `context_paths` diff), macOS **`launchd` LaunchAgent** (`gapp service install/uninstall/status/logs`) with silent `Gemini.app` background launch, persistent `cua-driver mcp` session + token-bucket rate limiter, silent background **Chat Mode**, persistent **`session_key` conversation binding**, **`QUOTA_LIMITED`** detection, and **`doctor` UI contract checks** for `Gemini.app 1.156.8.1774`. See [docs/troubleshooting-and-evolution.md](docs/troubleshooting-and-evolution.md) and [docs/phase4-architecture-and-journey.md](docs/phase4-architecture-and-journey.md).

Turn macOS native **Gemini.app (Task Mode + Connected Folders)** into a **zero-focus-stealing background worker** for **Claude Code, Codex, Antigravity, Cursor, OpenCode**, or any shell script — via a single **CLI + Stdio MCP Server + Agent Skill**.

No OAuth token extraction. No cookie scraping. No private API reverse engineering. Just standard macOS Accessibility (`cua-driver`) + local file handoff through your own official `/Applications/Gemini.app`.

---

## Why?

If you subscribe to **Google AI Pro / Ultra**, your **Gemini App** quota is **separate** from coding-agent quotas (Antigravity, Claude Code, Codex, etc.).

macOS native `Gemini.app` includes **Task Mode** with **Connected Folders** — it can read/write local files, run offline `python3` / `swift` / `git` / `node`, invoke built-in approval-free `google:search` / `google:browse`, and fan out subagents. However, its sandbox **cannot** drive your logged-in browser, run full `xcodebuild`/Simulator, or execute unattended `curl`/`git push`.

Instead of manually copy-pasting prompts back and forth as a human router:

```mermaid
flowchart LR
    A["Host Agent\n(Claude Code / Codex /\nAntigravity / Cursor)"] -->|"1. Write task.md + data\ninto workdir"| FS["Local Folder\n(Pre-authorized Connected Folder)"]
    A -->|"2. Background AX (~6s flock)\nNew Task -> Mount narrowest folder -> Send"| G["macOS Gemini.app\n(Task Mode · Separate Quota)"]
    G <-->|"3. Read context, run offline tools /\ngoogle:search, write result.md"| FS
    FS -->|"4. Sentinel detected\nRead result.md & verify/compile/commit"| A
```

---

## What Works vs. What Doesn't (Empirically Verified on macOS)

| Capability in `Gemini.app` Task Mode | Status | Details |
| :--- | :---: | :--- |
| Read/write files inside Connected Folders | ✅ Supported | Built-in file tools + `bash`; 24h temporary backups |
| Offline `bash`, `python3`, `git`, `swift`, Homebrew `node` | ✅ Supported | Commands >10s auto-background without being killed |
| Built-in web search (`google:search`, `google:browse`) & Workspace | ✅ Approval-free | No confirmation prompt; great for deep research |
| Parallel sub-research fan-out | ✅ Supported | Internal subagent support inside Task Mode |
| Terminal networking (`curl`, `git push`, `pip`/`npm install`) | ❌ Blocked / prompts | Default offline sandbox; enabling network pops a blocking UI approval card |
| Logged-in browser automation / host private `~/.local/bin` CLIs | ❌ Sandboxed | `$HOME` is isolated inside Gemini's sandbox directory |
| Full `xcodebuild` / iOS Simulator / keychain signing | ❌ Limited | CommandLineTools/sandbox restrictions prevent full Xcode pipelines |

**Best split**: Let your host agent handle browser scraping, full builds/tests, and git commits; delegate deep web research, long docs/PRDs, copywriting, offline data/image scripts, and scoped repo drafts to `gemini-app-delegate`.

---

## Key Features

- **Zero Focus Stealing & Cross-Space**: Drives `Gemini.app` via `cua-driver` background Accessibility (`delivery_mode="background"`). Works even while you are in another full-screen macOS Space.
- **Least-Privilege Folder Resolution**: Dynamically reads your pre-authorized Connected Folders and mounts the **deepest** folder matching `--workdir` (e.g. `~/dev/my-app` instead of `~/dev`). Refuses mounting `~` unless `--allow-home` is explicitly passed.
- **Work Directly in Project Repos (Git-Clean)**: Writes handoff artifacts to `<workdir>/.gemini-handoff/<job-id>/` and adds `.gemini-handoff/` only to `.git/info/exclude` (never mutates tracked `.gitignore`).
- **Multi-Agent Concurrency Safe**: Holds an exclusive `flock` only for the ~6s UI dispatch phase, then releases immediately so multiple agents can run parallel background `Gemini.app` tasks concurrently.
- **Zero Python Dependencies**: Pure Python 3.9+ stdlib. Ships both a CLI and a built-in JSON-RPC 2.0 Stdio MCP server (`--mcp`).
- **Bilingual (EN / ZH)**: Supports English & Simplified Chinese macOS `Gemini.app` UI and auto-matches prompt language.

---

## Prerequisites

1. **Apple Silicon Mac** running **macOS 15+** with native **`/Applications/Gemini.app`** installed and signed into an account with Task Mode enabled.
2. **Pre-authorize at least one folder once** in `Gemini.app`: open a new conversation → switch to **Task** mode → click **Folders** → **Add new folder...** (e.g. `~/dev` or `~/Downloads`). Once pre-authorized, `gemini-app-delegate` can attach it automatically with zero file-picker popups.
3. **Install [`cua-driver`](https://github.com/trycua/cua)** (open-source macOS background AX driver) and grant Accessibility permission:
   ```bash
   brew install --cask cuadriver
   # or: curl -fsSL https://cua.ai/driver/install.sh | bash
   cua-driver permissions grant
   ```

---

## Installation & Beginner Guide (3 Steps)

1. **Install `cua-driver` & grant Accessibility permission**:
   ```bash
   brew install --cask cuadriver
   cua-driver permissions grant
   ```
   Open `/Applications/Gemini.app` and sign in. (Chat Mode works out of the box with no folder setup; if you also want Task Mode, pre-authorize at least one folder once under **Task → Folders → Add new folder...**.)

2. **Install this fork**:
   ```bash
   uv tool install --reinstall git+https://github.com/yfandragon/gemini-app-delegate.git
   ```

3. **Verify setup**:
   ```bash
   gemini-app-delegate doctor
   ```
   When `"ok": true` and `ui_contract.ok` is `true`, you are ready to go.

---

## Common Use Cases

### 1. Fast Background Q&A (Chat Mode — Default, Zero Popups)
```bash
gemini-app-delegate run --prompt "Explain reverse proxies in simple terms"
```

### 2. Multi-Turn Conversations Without Losing Context (`--session-key`)
Bind a topic key so follow-ups always return to the same `Gemini.app` conversation (even if you manually clicked another chat in between):
```bash
gemini-app-delegate run --session-key learn-k8s --prompt "Remember I know Docker basics."
gemini-app-delegate run --session-key learn-k8s --prompt "Give me a 7-day Kubernetes study plan."
gemini-app-delegate sessions
```
Pass `--new-chat` to start a fresh thread under that key.

### 3. Code Review / Doc Analysis Without Folder Dialogs (`--context-path`)
Pack local files or directories into Chat Mode (automatically skips `.git`, `node_modules`, binary files, `.env`, `*.pem`, `*.key`, and secret-named files):
```bash
gemini-app-delegate run \
  --session-key code-review \
  --context-path ~/dev/my-app/src \
  --prompt "Summarize this module's architecture and highlight potential bugs"
```

### 4. Local File Edits or Offline Scripts (Task Mode `--workdir`)
```bash
# Read-only Task analysis
gemini-app-delegate run --workdir ~/dev/my-app --prompt "Audit architecture and write a refactor plan" --no-wait

# Direct file edits inside workdir
gemini-app-delegate run --workdir ~/dev/my-app --direct --prompt "Update docs/ per spec" --no-wait

# Check status, wait, or read result
gemini-app-delegate status <job_id>
gemini-app-delegate wait <job_id> --timeout 600
gemini-app-delegate read <job_id>
gemini-app-delegate jobs
```

---

## Phase 4 Quick Start: `gapp` CLI + `gappd` OpenAI Gateway (Recommended)

### 1. Optional Background Service (`launchd`, user-level, no `sudo`)
```bash
gapp service install    # Start gappd on 127.0.0.1:18789 and enable login auto-start
gapp service status     # Inspect gappd, cua-driver, and Gemini.app window cache
gapp service logs       # View daemon stdout/stderr logs
gapp service uninstall  # Cleanly stop and remove LaunchAgent with zero residue
```

### 2. Connect Any OpenAI-Compatible Client
Point Orca, OpenCode, Cursor, Raycast, or Cherry Studio to:
- **Base URL**: `http://127.0.0.1:18789/v1`
- **API Key**: empty or any placeholder (set `GAPP_API_KEY` env var to enforce Bearer auth)
- **Models**: `gemini-app/current` (recommended default — keeps your active `Gemini.app` model with zero switch overhead), `gemini-app/fast`, `gemini-app/deep`

### 3. Fast Terminal CLI (`gapp`, zero host LLM)
```bash
gapp "Explain consistent hashing in simple terms"
git diff | gapp -s code-review "Review for bugs and edge cases"
gapp -s arch -c ~/dev/my-app/src "Trace the data flow"   # Incremental diff from turn 2+
gapp chat -s my-topic                                   # Interactive streaming REPL
```

---

## MCP Integration (Claude Code / Codex / Antigravity / Cursor / Orca)

`gemini-app-delegate --mcp` exposes 7 MCP tools: `gemini_app_doctor`, `gemini_app_folders`, `gemini_app_delegate`, `gemini_app_status`, `gemini_app_wait`, `gemini_app_read_result`, and `gemini_app_jobs`.

Add to your MCP config (`claude_desktop_config.json`, `.mcp.json`, `~/.codex/config.toml`, Cursor MCP settings, or Antigravity `mcp_config.json`):

```json
{
  "mcpServers": {
    "gemini-app-delegate": {
      "command": "gemini-app-delegate",
      "args": ["--mcp"]
    }
  }
}
```

You can also install the bundled Agent Skill from [`skills/gemini-app-delegate/SKILL.md`](skills/gemini-app-delegate/SKILL.md) so your agents automatically know when to delegate vs. execute locally.

---

## Caveats & Responsible Use

- **Single-window behavior**: `Gemini.app` has one main window. Dispatching a background task switches that window to a new Task conversation (without stealing system focus from your active app). If you want complete visual isolation while browsing `Gemini.app` simultaneously, consider placing `Gemini.app` on a `cua-driver` virtual `agent_display`.
- **English UI note**: Multilingual identifiers and labels are included; if Google changes UI strings in a future `Gemini.app` update, open an issue with `cua-driver call get_window_state` element labels and we'll update the matchers.
- **Disclaimer**: This is an unofficial local macOS Accessibility bridge intended for personal single-user productivity with your own installed `Gemini.app`. It never extracts OAuth tokens, scrapes cookies, or bypasses sandboxes. Please respect Google's Terms of Service and avoid abusive high-frequency automation.

## License

[MIT](LICENSE)
