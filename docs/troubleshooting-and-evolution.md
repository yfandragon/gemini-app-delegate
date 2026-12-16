# 排查经历、演进前因后果与改造全记录（Phases 1–3）

> 本文档记录了基于上游 [`monkey-sking/gemini-app-delegate`](https://github.com/monkey-sking/gemini-app-delegate)（v0.1.0, `eaa5609`）在 macOS（Apple Silicon）+ 中文新版 `Gemini.app`（`1.156.8.1774`）环境下落地到 Orca Bot / Codex / DeepSeek Harness（`dsh`）过程中，遇到的问题、排查根因、三阶段改造细节、踩坑记录与实测结果。

---

## 一、前因后果：为什么要做三阶段改造？

### 原始痛点（上游 v0.1.0 在新版 `Gemini.app` 下的表现）
1. **目录选择失败**：新版中文 `Gemini.app`（`1.156.8.1774`）把 Task 模式的「Connected Folders」下拉菜单改成了带「🔍 搜索文件夹」输入框的搜索式 `NSMenu`，后台 AX 树不再直接暴露旧版 `AXMenuItem` 列表，导致原版 `read_authorized_folders` / `dispatch_task` 找不到目录并可能清空缓存。
2. **授权弹窗打断**：在已授权目录（如 `~/Environment/project/gemini-handoff`）内按 `gem-<job_id>/` 新建嵌套子目录时，`Gemini.app` 会弹出「要授予对 `gem-...` 的访问权限吗？」审批卡片，阻塞无人值守执行。
3. **简单问答过慢且打扰前台**：每次问答必走 Task 模式，导致前置下拉菜单搜目录（~12–15s、菜单浮出、切屏输入）+ 云端读写 `task.md`/`result.md` + 5s 轮询，简单打招呼也要耗费 ~1 分钟。
4. **多轮对话串台与读代码不方便**：
   - 仅靠当前打开的窗口发消息时，一旦手动切去别的对话或触发新对话，下一轮就会串台并丢失上下文；
   - 只是想让 Gemini 读几个代码文件做审查/分析，却要走 Task 文件夹审批流程。

---

## 二、三阶段改造全览（对应 Git 提交历史）

| 阶段 | Commit | 核心目标 | 关键改动 |
| :--- | :--- | :--- | :--- |
| **基线** | `eaa5609` | 上游原版 `0.1.0` | Task 模式后台派发、CLI + Stdio MCP |
| **阶段 1** | `feat(task): 阶段1...` | 跑通新版 Task 模式 | 兼容中文「搜索文件夹」菜单 + 专用中转目录平铺 `<job_id>-task.md` / `<job_id>-result.md` 免子目录审批 |
| **阶段 2** | `feat(chat): 阶段2...` | 速度提升与零打扰 | 新增默认纯后台 Chat 直通模式（跳过文件夹弹窗/切屏/中转文件），`cua-driver` 单次 `run_script` 派发 + 200ms 轮询，不碰系统剪贴板，加 `dispatch.lock` 与 2s 冷却 |
| **阶段 3** | `feat(session,context): 阶段3...` | 稳定工程化落地 | `session_key` 会话强绑定防串台、`context_paths` 本地代码打包过滤敏感/二进制、定向 `query` + 稳定态状态机、`QUOTA_LIMITED` 限流识别、`UI_ADAPTER` + `doctor` 契约自检 |

---

## 三、一路排查的典型坑与解法

### 坑 1：SwiftUI 侧边栏会话切换报 `-25205 / -25200` 与 `AXSelected transition`
- **现象**：在后台切换 `Gemini.app` 左侧栏会话 `sidebar.conversation.c_<id>` 时，直接对 `AXButton` 调用 `AXPress` 会返回 `-25205` 或 `-25200`；改为点击其父级 `AXRow` 时，界面实际成功切走了，但 `cua-driver` 会报错 `coordinate click did not produce a stable AXSelected transition; last_readback=Some((false, true))`。
- **根因**：SwiftUI `NSOutlineView` 中，`AXRow` 的 `selected` 属性始终为 `false`，真正的选中态维护在子级 `AXButton`（`sidebar.conversation.c_<id>`）的 `selected` 属性上。
- **解法**：在 `_build_chat_dispatch_js` 的 `clickSidebarConv` 中，先对父级 `AXRow` 执行后台点击（`delivery_mode: "background", post_action_wait: "none"`），`try/catch` 忽略 `AXRow` 的 `AXSelected` 校验告警，随后刷新 AX 树并严格以**子级 `AXButton.selected === true`** 复核是否真正切换成功。

### 坑 2：原版 `_el_texts` 忽略 `automation_id`
- **现象**：`doctor` UI 契约自检时，控件明明存在于 AX 树中，按 `tab_stop_model_selector` 匹配却返回 `False`。
- **根因**：`cua-driver` 返回的控件 JSON 中，SwiftUI 标识放在 `automation_id` 字段而非 `identifier`，原版 `_el_texts` 只读取 `identifier`。
- **解法**：将 `_el_texts` 统一改为 `el.get("automation_id") or el.get("identifier") or ""`。

### 坑 3：`query` 轮询误匹配回答正文 & `\ufffc` 占位符
- **现象**：如果回答正文恰好提到 `copy-button` 或 `stop_button`，宽泛文本匹配会误判按钮数量；此外 `AXTextArea` 文本中常夹带 `\ufffc`（Object Replacement Character）。
- **解法**：
  - 所有按钮计数和状态检测（`isStopBtn`、`isCopyBtn`）严格限定 `role === "AXButton"`；
  - 停止按钮消失后进入 `VERIFYING_STABLE`，间隔 350ms 连续两次对比完整正文签名一致后再返回；
  - `_clean_ax_reply_text` 自动清除 `\ufffc` 并规范化多余空行。

### 坑 4：避免静默模型降级与死循环重试
- **原则**：不做脚本规则自动切换 Pro/Flash，默认**严格沿用用户在 `Gemini.app` 手动选定的模型**（仅显式传入 `model` 参数时切换）；检测到限流/额度异常时直接结构化返回 `code: "QUOTA_LIMITED"`、`retryable: false`，方便 Orca Bot / `codex` / `dsh` 立即止损并回退主模型。

---

## 四、主要新增与扩展接口（向后兼容上游）

### 1. MCP `gemini_app_delegate` / CLI `run` 新增参数
- `session_key`（CLI `--session-key`）：稳定会话标识（默认 `<caller>:default`），绑定到单个 `Gemini.app` 对话，跨轮次保留记忆、切走自动切回。
- `context_paths`（CLI `--context-path`）：本地文件或目录列表，本地打包文本内容并自动过滤二进制文件及 `.env` / `*.pem` / `*.key` / `secret` 等敏感文件，直接注入后台 Chat 模式，**不触发 Task 文件夹授权弹窗**。
- `max_context_bytes`（CLI `--max-context-bytes`）：打包上下文总字节预算（默认 `120000`，硬上限 `200000`）。
- `mode`（CLI `--mode`）：`auto`（默认，无 `workdir` 时走纯后台 Chat；传 `context_paths` 仍走 Chat）/ `chat` / `task`。
- `new_chat`（CLI `--new-chat`）：显式开启新对话（已取消阶段 2 的 10 轮强制重置）。

### 2. 新增 CLI 子命令与自检增强
- `gemini-app-delegate sessions --json`：查看当前 `~/.cache/gemini-app-delegate/sessions.json` 中的会话绑定映射。
- `gemini-app-delegate doctor --json`：自动读取 `/Applications/Gemini.app/Contents/Info.plist` 版本并与 `UI_ADAPTER` 契约比对，校验 5 项核心控件（`window`、`sidebar_or_new_chat`、`input_textarea`、`model_selector`、`mode_control_or_active_chat`）。

---

## 五、实测验证数据（基于 `Gemini.app 1.156.8.1774`）

| 测试项 | 实测结果 | 关键指标 |
| :--- | :--- | :--- |
| `doctor --json` + `py_compile` + MCP `tools/list` | ✅ 通过 | `ok: true`，5 项 UI 契约全通过，新增参数已暴露 |
| `pack_context_paths` 过滤单测 | ✅ 通过 | 纳入 `.py`，跳过 `.env` / `secret.key`（`sensitive`）与 `.bin`（`binary`） |
| Session 首轮绑定（Chat 模式） | ✅ 通过 | 本地派发 `3.12s`，端到端 `9.62s`，生成并绑定 `conversation_id` |
| 后台切走后防串台自动切回 | ✅ 通过 | `switched_session: true`、`started_new_chat: false`，端到端 `23.94s`，准确找回前轮上下文 |
| `context_paths` 大文本本地打包直通（~14KB） | ✅ 通过 | 本地派发 `1.63s`，端到端 `13.56s`，零授权弹窗 |
| 剪贴板与前台焦点隔离 | ✅ 通过 | 全程系统剪贴板 SHA-256 零变化，前台焦点未离开宿主应用 |

---

## 六、安装与回滚方式

### 从本仓库安装（`uv tool`）
```bash
uv tool install --reinstall git+https://github.com/yfandragon/gemini-app-delegate.git
```

### 还原回官方上游原版
```bash
uv tool install --reinstall git+https://github.com/monkey-sking/gemini-app-delegate.git
```

### 清理本地运行时缓存
```bash
rm -rf ~/.cache/gemini-app-delegate
```
