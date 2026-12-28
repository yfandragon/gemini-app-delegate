# 第四阶段演进全记录：从 `gapp` 失灵、耗时解剖到 `gappd` 通用网关架构

> 本文记录了在完成 [Phases 1–3](troubleshooting-and-evolution.md) 后，真实投入 Orca + DeepSeek Harness（`dsh`）日常使用时暴露出的新痛点、完整的架构师推演与风控评估、以及 Phase 4（`gappd` 本地网关 + SSE 流式输出 + 极速 `gapp` CLI + macOS `launchd` 开机自启 + 桥接深度优化）的设计方案与实测结果。

---

## 一、来时路：现场问题诊断（为什么必须升级架构？）

在 Phase 3 刚落地时，单看功能已经跑通了 Chat 直通、`session_key` 防串台、`context_paths` 本地代码打包。但真正在主力工作流里使用后，立刻暴露了**四个结构性痛点**：

### 1. 痛点一：明明写了 `gapp`，宿主却不调用（控制面混入数据面）
在实际使用 Orca（主模型 `DeepSeek V4.1 Flash · 最大`）时，连续出现了两次典型未触发：
- **现场 A（打断一次后没调 `gapp`）**：第一轮输入 `gapp 继续 我们当前的方案不会产生临时文件吧`，在 28s 时手动中断；第二轮补了一句 `准确说是中间文件`（未再写 `gapp`）。结果宿主模型用 35s 自己 `grep` 并读取本地 `cli.py` 后直接回答，完全没有走 `gapp`。
- **现场 B（明确写着 `gapp` 还是没调）**：输入 `gapp 我们目前还在使用gapp吗`，宿主模型思考 27s 后自行检查本机进程与 MCP 工具列表并回答，同样没有调用 `gapp`。

**架构级根因**：
1. **In-Band Signaling（控制面指令混入数据面自然语言）**：`gapp` 只是发给通用 LLM 的普通文本前缀，没有任何确定性前置拦截器。
2. **高推理模型“自主裁量”反噬**：宿主模型开启最高思考强度后，会主动判断“这个问题问的是本地仓库实现或宿主自身进程状态，`Gemini.app` 看不到本机进程，自己查更合理”，于是合理地跳过了 MCP。
3. **打断破坏无状态路由**：手动中断后，第一轮未发出的工具调用意图被丢弃，第二轮没有任何机制保证会话继续绑定到 `gapp`。
4. **工具名与契约弱绑定**：MCP 服务在 Orca 里叫 `gapp`，但暴露的工具名是 `gemini_app_delegate`，没有硬性的前缀拦截规范。

> **核心结论**：只要路由决定权还交由通用 LLM 自由裁量，靠自然语言前缀 `gapp` 永远只能做到约 85%–95% 概率触发，且宿主越聪明越容易“自作主张”。要做到 **100% 必达**，路由必须从“LLM 软提示”上移到“协议/命令层硬路由”。

---

### 2. 痛点二：本机安装脱节隐患（`uv tool` 与源码仓库分离）
排查本机运行环境时发现：
- 全局命令位于 `~/.local/bin/gemini-app-delegate`（用户级 `uv tool` 全局安装），实际运行文件在 `~/.local/share/uv/tools/gemini-app-delegate/lib/python3.12/site-packages/gemini_app_delegate/cli.py`。
- 该环境的 `uv-receipt.toml` 仍记录来自上游原版 `monkey-sking/gemini-app-delegate`，而三阶段改动曾直接热补丁写入 `site-packages`（目录中留有 `cli.py.orig`、`cli.py.phase1.bak`、`cli.py.phase2.bak`）。
- **隐患**：本地仓库修改不会自动生效；一旦执行 `uv tool upgrade --all`，上游原版代码会直接覆盖三阶段改造成果。
- **解法**：切换为 `uv tool install --editable --force <local_repo_path>`，让全局命令实时指向本地 Git 仓库，并顺手注册短命令 `gapp`。

---

### 3. 痛点三：端到端延迟解剖（为什么简单查个天气要 30–60 秒？）
读取 `~/.cache/gemini-app-delegate/jobs/` 中的真实作业记录（例如 `gem-20261216-200446-65e383` 查洛杉矶天气）：
- `dispatch_ms`：**`1499 ms`（1.5 秒）**
- `elapsed_sec`：**`32.54 s`**
- `active_model`：**`Neon 高，选择模型`**
- 再叠加外部宿主 `DeepSeek V4.1 Flash (最大)` 自身的思考与二次复述耗时（27s–35s）。

真实耗时由四段叠加而成：

| 耗时环节 | 实测耗时 | 占比 | 根因 |
| :--- | :---: | :---: | :--- |
| **1. 宿主思考 + 二次转述（双大脑税）** | 20s – 45s | ~50% | 前台 LLM 先思考是否调 MCP，拿到 Gemini 答案后再思考并重新组织语言输出 |
| **2. `Gemini.app` 云端推理** | 8s – 31s | ~35% | `Gemini.app` 一直停在 `Neon 高` 档位，简单查询也走重推理 |
| **3. 无流式（TTFT = 总耗时）** | 首字等 30s+ | 体感放大器 | 必须等 `stop_button` 消失 + 两次全量 AX 扫描才一次性返回全文 |
| **4. 本地桥接机械损耗** | 3s – 6s | ~15% | 每次 `cua.call()` 冷启进程、固定 2s 冷却、多处硬编码 `sleep`、收尾两次 `getEls(22, 1500)` 全量树扫描、阻塞式开侧边栏捕获 `conversation_id` |

---

### 4. 痛点四：受限于 Orca，难以跨工具无缝复用
仅靠 MCP 接入时，每次都要在对话里打 `gapp`，离开 Orca 到终端、Raycast、Cursor、OpenCode 等工具里又不方便统一使用。最初设想“放到一个专门调用这个 MCP 的智能体 CLI 中解耦”，但推演后发现：**如果 CLI 内部仍包一层宿主 LLM 去调 MCP，依然存在“双大脑税”（既多花延迟又多耗宿主额度）**。

---

## 二、架构演进决策：把 `Gemini.app` 升格为「本地模型基础设施（`gappd`）」

与其把 `Gemini.app` 包装成“需要另一个 Agent 当传话筒的 MCP 工具”，不如让它直接提供整个 AI 生态最通用的标准接口——**OpenAI 兼容 HTTP API + SSE 流式输出**，同时为终端和 Hook 提供零宿主 LLM 的极速通道：

```mermaid
flowchart LR
    subgraph Clients["四大零摩擦入口（彻底脱离单一客户端绑定）"]
        C1["Orca / OpenCode / Cursor / Raycast\n(OpenAI 兼容模型下拉选择，零前缀)"]
        C2["终端极速 CLI: gapp\n(零宿主LLM，支持管道/流式/REPL)"]
        C3["宿主前置 Hook (/gapp)\n(在宿主大脑之前确定性硬拦截)"]
        C4["薄 MCP Server (--mcp)\n(编码Agent自主外包/Task模式专用)"]
    end

    subgraph Daemon["gappd 本地常驻守护进程 (127.0.0.1:18789)"]
        API["OpenAI /v1/chat/completions (SSE)\n+ /v1/delegate"]
        SCHED["状态化会话映射 / FIFO排队 / 令牌桶 /\n单调流式状态机 / 增量 Diff 打包"]
        CUA["常驻 cua-driver MCP 长连接\n+ 窗口句柄缓存 + 静默按需拉起"]
    end

    C1 --> API
    C2 --> API
    C3 --> API
    C4 --> API
    API --> SCHED
    SCHED --> CUA
    CUA --> G["macOS Gemini.app\n(独立 Pro/Ultra 额度池)"]
```

### 核心术语与大白话对照（便于团队/个人沉淀）

| 术语 | 一句话大白话 | 在本系统里的作用 |
| :--- | :--- | :--- |
| **Daemon (`gappd`)** | 一直在后台待命的小管家 | 常驻守护进程，保持 `cua-driver` 长连接与内存态会话映射，免去冷启动 |
| **OpenAI 兼容 API** | AI 界的“Type-C 通用插座” | 让 Orca / Cursor / OpenCode / Raycast 等直接把 `Gemini.app` 当本地模型插上就用 |
| **TTFT（首字延迟）** | 提问后看到第一个字蹦出来的等待时间 | 通过 AX 增量流式 + 极速桥接，把首字等待从 30s+ 压到数秒内 |
| **SSE（流式输出）** | “打字机效果”实时吐字通道 | `Gemini.app` 边生成、本地边按 350–400ms 增量往外推字，不用等整段写完 |
| **Hook（钩子）** | 门口拦路器 | 在宿主大模型介入前拦截 `/gapp`，实现 100% 确定性直达 |
| **令牌桶限流** | 带“免排队券”的智能冷却 | 允许突发连续追问 3 句 0 秒冷却，同时限制长窗口高频请求防风控 |
| **增量 Diff** | 代码上下文只传改动的那几行 | 同一会话第 2 轮起只发文件差异，大幅减少 Gemini 云端读题时间（Prefill） |

---

## 三、前四层优化架构设计 & 风险评估与兜底方案

在正式编码前，针对前四层改造的 6 个核心工程风险完成逐项评估与兜底锁定：

### 第一层：`gappd` 通用网关 + 极速 `gapp` CLI
1. **【中-高风险】OpenAI 无状态 `messages[]` vs `Gemini.app` 有状态窗口的历史冲突**
   - *风险*：OpenAI 客户端每轮都会发送完整 `messages` 历史数组；若全量输入给已有上下文的 `Gemini.app`，会重复灌入旧对话导致越聊越慢甚至混乱。
   - *兜底*：设计 `ConversationMapper`，优先使用显式 `session_key` / `X-Session-Key` / `user`，否则基于 `(system_prompt, first_user_message)` 生成稳定指纹；维护该 `session_key` 已同步的消息前缀——只要确认是同一段对话顺延追加了新 `user` 消息，**仅抽取最新这一句增量发送**（`force_new_chat=False`）；一旦发现历史被编辑、分叉或重启过新对话，自动以整理后的上下文开启新会话（`force_new_chat=True`）。
2. **【中风险】编码 Agent `tool_calls` 协议边界**
   - *定位*：`Gemini.app` Chat 模式不原生输出结构化 OpenAI `tool_calls`。因此 OpenAI API 入口定位于**直接对话、深度搜索、架构讨论、Code Review、Plan 规划**；需要操控本地终端/改文件的 Agent 循环仍走薄 MCP（`gemini_app_delegate`）与 Task 模式。
3. **【低风险】安全与并发碰撞**
   - *兜底*：HTTP 服务严格绑定 `127.0.0.1`（可选 `GAPP_API_KEY` Bearer 鉴权）；进程内采用 FIFO 队列串行化窗口调度，并保留跨进程 `dispatch.lock` 文件锁。

### 第二层：AX 增量流式读取 → SSE 实时吐字
4. **【高风险】流式期间文字重排 / “思考中、正在搜索”提示折叠导致乱码**
   - *风险*：`Gemini.app` 在吐字前可能先显示“正在搜索…”或“思考中”，或流式途中微调 Markdown 排版，若盲目按长度切片会造成前端文本重复或错乱。
   - *兜底*：`MonotonicStreamTracker` 单调增量状态机：
     - 过滤常见瞬态提示横幅（`正在搜索`、`思考中`、`Searching`、`Thinking` 等），等待正文出现再开始吐字；
     - 严格校验 `current_text.startswith(emitted_text)` 时才推增量 `delta`；若中途出现前缀重排，暂缓推送直到单调恢复或收尾时在安全边界补齐；
     - 客户端断开（`BrokenPipeError` / `Ctrl+C`）时立即触发 `cancel_event` 停止轮询并尝试后台点击 `stop_button`。

### 第三层：虚拟模型档位路由（`current` / `fast` / `deep`）
5. **【中-高风险】原版切模型失败 3 次回退前台抢焦点隐患**
   - *源码实证*：原 `cli.py` 在 `attempt >= 3` 时会把 `hotkey` 切为 `"foreground"`，一旦界面标签没匹配上就会反复快捷键切屏抢焦点。
   - *兜底*：
     - 默认模型为 `gemini-app/current`（零切换、零打扰）；
     - 严格限定模型切换仅允许 `delivery_mode="background"`，**彻底删除 `foreground` 回退逻辑**；
     - 通过实测本机 `Gemini.app 1.156.8.1774` 真实模型按钮文案确定 `fast` / `deep` 映射规则；若后台切换未命中目标，清晰返回错误提示而不抢占用户前台窗口。

### 第四层：本地桥接引擎深度压榨
6. **【中风险】长连接自愈、异步捕获竞态、收尾完整性与 Diff 回退**
   - **常驻 `cua-driver mcp`**：`PersistentCuaClient` 维护长连接管道并缓存 `(pid, window_id)`；仅对只读查询做断线自愈重启，**绝不对发送按钮或写动作自动重试**；若长连接启动受限，无缝回退 `cua-driver call`。
   - **异步捕获 `conversation_id` 竞态锁**：回答完成后立刻向用户返回内容，另起后台线程加锁打开/关闭侧边栏记录 `conversation_id`；若下一轮在前一轮还未记录完时立刻到达，通过同一把捕获锁短暂等待落盘后再发，兼顾“零等待交付”与“100% 不串台”。
   - **条件微轮询 + 瘦身收尾校验**：以 50ms 条件检测替代固定 320–400ms `sleep`；收尾保留 `!hasStop && copyCount >= targetCopies` 与双重文本签名对比，避免长文本截断。
   - **令牌桶限流**：容量 3、持续恢复速率 1 token / 3s——正常连续追问 3 轮 0ms 等待，高频并发自动平滑限流。
   - **`context_paths` 增量 Diff**：严格绑定 `(session_key, conversation_id)`；若为首轮、开启新对话、会话变更、改动文件超过 50% 或 Diff 体积大于全量的 60%，自动安全回退全量快照。

---

## 四、生命周期与开机自启设计（Zero-Touch 原则）

梳理全链路 4 个组件后，确定采用 **「用户级 `launchd` 常驻 + `Gemini.app` 后台静默按需拉起」** 组合方案：

| 组件 | 生命周期策略 | 说明 |
| :--- | :--- | :--- |
| **`gappd` 守护进程** | macOS `LaunchAgent` 开机自启（`KeepAlive: true`） | 纯 Python 标准库常驻（~20MB 内存、空闲 0% CPU），无弹窗；崩溃自动拉起 |
| **`Gemini.app`** | 按需后台静默拉起 | 检测不到窗口时自动执行 `open -g -j -a /Applications/Gemini.app`（`-g` 不抢焦点、`-j` 隐藏启动） |
| **`cua-driver`** | 由 `gappd` 保持 `mcp` 长连接 | 自动复用已授权的 `CuaDriver.app` 权限 |
| **终端 `gapp` CLI** | 零配置随手可用 | 若未安装开机自启，执行 `gapp` 时自动检测并在后台拉起 `gappd` |

**防坑设计**：
- LaunchAgent plist 显式注入 `EnvironmentVariables.PATH`（包含 `/opt/homebrew/bin`、`/usr/local/bin`、`~/.local/bin`），避免 macOS `launchd` 默认极简 `PATH` 导致找不到 `cua-driver`。
- 提供显式可控命令：`gapp service install` / `uninstall` / `status` / `logs`，全部落在用户目录 `~/Library/LaunchAgents/`，无需 `sudo`，随时一键清理零残留。

---

## 五、Phase 4 模块改动清单

- `pyproject.toml` & `__init__.py`：升级至 `0.2.0`，新增全局命令入口 `gapp`（继续保持零第三方 Python 依赖）。
- `src/gemini_app_delegate/cua_session.py`：常驻 `cua-driver mcp` 客户端、断线恢复、窗口句柄缓存与 `Gemini.app` 后台静默拉起。
- `src/gemini_app_delegate/streaming.py`：令牌桶限流、增量 Diff 上下文追踪、`MonotonicStreamTracker`、微轮询 Dispatch JS、流式等待与异步 `conversation_id` 捕获。
- `src/gemini_app_delegate/daemon.py`：`gappd` HTTP/SSE 服务（`/v1/chat/completions`、`/v1/models`、`/v1/delegate`、`/health`）、`ConversationMapper`、FIFO 调度队列。
- `src/gemini_app_delegate/service.py`：macOS `launchd` LaunchAgent 生成、安装、卸载、状态检查与日志查看。
- `src/gemini_app_delegate/gapp_cli.py`：极速 `gapp` CLI（直通问答、管道输入、交互式 `chat`、`serve`/`status`/`stop`/`service`）。
- `src/gemini_app_delegate/cli.py`：新增 `serve`/`service` 子命令，并让 MCP Chat 模式自动优先复用运行中的 `gappd`（100% 向后兼容既有参数与接口）。
- `tests/test_phase4.py`：全套单元测试（流式状态机、令牌桶、增量 Diff、会话映射、HTTP/SSE 接口、plist 生成、CLI 解析）。

---

## 六、实测验证数据（基于 `Gemini.app 1.156.8.1774` + 本机 `uv tool --editable`）

### 1. 自动化测试与契约检查
- `python3 -m unittest discover -s tests -v`：**25/25 全部通过**（覆盖原有 14 项及 Phase 4 新增 11 项：令牌桶突发与限流、单调流式状态机与跨轮防串台抽取、`context_paths` 增量 Diff 与安全回退、`ConversationMapper` 增量映射、本地 HTTP/SSE 接口与鉴权、`launchd` plist 生成、`gapp` 管道 CLI 解析，以及仓库零个人路径/邮箱扫描）。
- `gapp --version` / `gemini-app-delegate --version`：均为 `0.2.0`，通过 `uv tool install --editable` 绑定至本地仓库。
- `gapp service install` + `gapp service status`：`com.gemini-app-delegate.gappd` LaunchAgent 加载成功，常驻监听 `http://127.0.0.1:18789`，`daemon_healthy: true`。
- `gemini-app-delegate doctor --json`：`ok: true`，`ui_contract.ok: true`，`gemini_app_version: 1.156.8.1774`。

### 2. 端到端真机联调实测

| 验证项 | 实测结果 | 实测关键指标与说明 |
| :--- | :---: | :--- |
| **`gapp` 直通问答（新会话）** | ✅ 通过 | `job_id: gem-20261216-215152-8503e2`，`dispatch_ms: 3825ms`，`rate_wait_ms: 0.0ms`，异步捕获 `conversation_id: c_2add6d77f21b4fb9` |
| **OpenAI `/v1/chat/completions` Turn 1（SSE）** | ✅ 通过 | `job_id: gem-20261216-215423-3d84c3`，开启新对话仅耗时 `dispatch_ms: 1831ms`（较此前 ~3.1s 提速明显），`rate_wait_ms: 0.0ms` |
| **OpenAI `/v1/chat/completions` Turn 2（SSE 增量续聊）** | ✅ 通过 | `job_id: gem-20261216-215455-6e0cc2`，`ConversationMapper` 精准剥离历史只发第 2 句，**`dispatch_ms` 降至 `754ms`**，**`rate_wait_ms: 0.0ms`**（零 2s 死等），准确回忆 Turn 1 暗号 `BLUE77`，且零旧轮复读 |
| **常驻连接与缓存状态** | ✅ 通过 | `gapp status` 显示 `persistent_mcp_alive: true`、`window_cached: true` |
| **系统剪贴板零污染** | ✅ 通过 | 联调前后 `pbpaste` SHA-256 均为 `3dfc1b3a7ab08d4665807fe6084b04f8b935ca0c58cd7e3e0e6c6134b6b04176`（零变化） |

> **实测补充观察**：当 `Gemini.app` 选在重思考档位（如 `Hydrogen 高` / `Neon 高`）时，思考阶段会先在客户端内部推演，短回答（~150 字以内）往往在思考结束时一次性写入 AX 节点；长篇多段回答则会随 AX 更新实时通过 SSE 增量吐出，整体依然严格受 `MonotonicStreamTracker` 保护不乱序。

### 3. MCP 工具契约收敛（2026-12-28 实测补充修复）
- **实测现象**：在 Orca 同一会话内连续用 `gapp` 测试连通性（`16:06`）与查询天气（`16:07`）时，`Gemini.app` 依然各自开启了新对话。
- **日志根因**：查看 `~/.cache/gemini-app-delegate/jobs/` 发现调用方按“话题”把 `session_key` 从 `orca-gapp-test-20261222` 换成了 `orca-gapp-weather-20261228`，且两次均显式传入 `new_chat: true`（`session_reset_reason: "explicit_new_chat"`），原因是原 MCP `session_key` 描述中含 `"session/topic identifier"`。
- **最小化修复**：保持“随时可拆卸、零入侵其他模型”的原则不变，仅在 `cli.py` 的 `MCP_TOOLS` 契约中明确约束：同一宿主对话内无论话题是否变化都必须复用同一个 `session_key` 并保持 `new_chat=false`；同时补充了 `gapp` 前缀直连委派路由提示。


