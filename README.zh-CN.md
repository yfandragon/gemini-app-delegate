# gemini-app-delegate

[English](README.md) | **简体中文** | [排查经历与三阶段改造全记录](docs/troubleshooting-and-evolution.md)

> **本 Fork 增强说明**：在原版 Task 模式基础上新增**纯后台 Chat 直通模式**（零抢焦点、零剪贴板、免文件夹弹窗）、**`session_key` 会话强绑定与防串台自动切回**、**`context_paths` 本地代码打包**（自动跳过二进制与 `.env`/密钥等敏感文件）、**`QUOTA_LIMITED` 限流结构化回传**以及针对 `Gemini.app 1.156.8.1774` 的 **`doctor` UI 契约自检**。完整前因后果、踩坑记录与实测数据见 [docs/troubleshooting-and-evolution.md](docs/troubleshooting-and-evolution.md)。

把 macOS 原生 **Gemini.app（任务模式 + 关联文件夹）** 变成 **Claude Code、Codex、Antigravity、Cursor、OpenCode** 以及任意脚本的**零抢焦点后台工作节点**——一套代码同时提供 **通用 CLI + Stdio MCP Server + Agent Skill**。

不抽 OAuth Token、不抓 Cookie、不逆向私有接口。完全基于标准 macOS 无障碍驱动（`cua-driver`）+ 官方 `/Applications/Gemini.app` 原生本地文件夹接力。

---

## 为什么做这个？

如果你订阅了 **Google AI Pro / Ultra**，你的 **Gemini App 额度** 和 Antigravity / Claude Code / Codex 等编码代理的额度是**互相独立**的。

macOS 原生 `Gemini.app` 自带 **任务模式（Task Mode）** 和 **关联文件夹（Connected Folders）**——它可以直接读写本地文件、跑离线 `python3` / `swift` / `git` / Homebrew `node`、免审批调用内置 `google:search` / `google:browse`、甚至内部并行派生子代理。但它的沙箱**做不了**登录态浏览器操控、完整 `xcodebuild`/Simulator 编译、或无人值守终端联网（`curl`/`git push`）。

与其每天自己当“人工传话筒”在两边复制粘贴，不如做成自动接力闭环：

```mermaid
flowchart LR
    A["宿主 Agent\n(Claude Code / Codex /\nAntigravity / Cursor)"] -->|"1. 将 task.md 与前置数据\n写入工作目录"| FS["本地目录\n(已预授权 Connected Folder)"]
    A -->|"2. 后台 AX (~6s 短锁)\n新建任务 -> 挂最窄目录 -> 提交"| G["macOS Gemini.app\n(任务模式 · 独立额度池)"]
    G <-->|"3. 读上下文、跑离线脚本 /\ngoogle:search，写回 result.md"| FS
    FS -->|"4. 检测到完成标记\n收回产物做编译/测试/提交"| A
```

---

## 实测能力边界（什么该派，什么别派）

| `Gemini.app` 任务模式能力 | 实测结论 | 关键原因 |
| :--- | :---: | :--- |
| 读写已授权目录内的本地文件 | ✅ 支持 | 内置文件工具 + `bash`，自动留 24h 临时备份 |
| 离线 `bash`、`python3`、`git`、`swift`、Homebrew `node` | ✅ 支持 | 超 10 秒自动转后台，不会被强杀 |
| 内置联网检索（`google:search` / `google:browse`）与 Google 生态 | ✅ 免审批 | 不弹确认卡，极适合深度调研 |
| 内部多子代理并行扇出 | ✅ 支持 | 适合大型调研与长文档分章审校 |
| 终端出网（`curl`、`git push`、`pip`/`npm install`） | ❌ 默认断网 | 开网络会弹人工审批卡片阻塞流水线 |
| 登录态浏览器自动化 / 宿主 `~/.local/bin` 私有 CLI | ❌ 沙箱隔离 | 沙箱 `$HOME` 与宿主主目录隔离 |
| 完整 `xcodebuild` / iOS 模拟器 / 钥匙串签名 | ❌ 受限 | 沙箱内不可用完整 Xcode 链路 |

**最优分工**：宿主 Agent 负责抓登录态网页数据、完整编译测试与 Git 提交；深度调研、长文案/PRD、配图渲染、离线数据脚本与限定范围的代码/文档初稿，全部自动委派给 `gemini-app-delegate` 消耗独立的 Gemini App 额度。

---

## 核心特性

- **零抢焦点 & 跨桌面空间**：走 `cua-driver` 纯后台无障碍（`delivery_mode="background"`），就算你在另一个全屏 macOS Space 看视频也不会打断你。
- **最小权限目录匹配**：自动读取你已预授权的 Connected Folders，挑选覆盖 `--workdir` 的**最窄目录**挂载（如只挂 `~/dev/my-app`，不挂 `~/dev`）；除非显式传 `--allow-home`，默认拒绝挂载整个家目录 `~`。
- **支持直接在项目目录干活（零污染 Git）**：在项目目录内生成 `.gemini-handoff/<job-id>/` 并自动把 `.gemini-handoff/` 写入 `.git/info/exclude`，绝不改动受版本追踪的 `.gitignore`。
- **多 Agent 并发安全**：仅在 ~6 秒的后台派单阶段持有 `flock`，提交后立刻释放，多个 Harness 可同时并行跑多个 `Gemini.app` 任务。
- **零 Python 第三方依赖**：纯 Python 3.9+ 标准库，自带 CLI 与 JSON-RPC 2.0 Stdio MCP（`--mcp`）。

---

## 前置准备

1. **Apple Silicon Mac（macOS 15+）**，安装官方原生 **`/Applications/Gemini.app`** 并登录支持任务模式的 Google 账号。
2. **在 `Gemini.app` 里预授权至少一个目录（仅需一次）**：新建对话 → 切到 **任务** 模式 → 点 **文件夹** → **添加新文件夹…**（如 `~/dev` 或 `~/Downloads`）。预授权后，本工具后台即可一键勾选，不再弹系统选框。
3. **安装开源驱动 [`cua-driver`](https://github.com/trycua/cua)** 并授予辅助功能权限：
   ```bash
   brew install --cask cuadriver
   # 或：curl -fsSL https://cua.ai/driver/install.sh | bash
   cua-driver permissions grant
   ```

---

## 安装与 3 分钟小白上手教学

### 第一步：安装底层驱动 `cua-driver` 并授权

1. 打开 macOS **终端（Terminal）**，安装 [`cua-driver`](https://github.com/trycua/cua)：
   ```bash
   brew install --cask cuadriver
   ```
2. 授予「辅助功能」权限（在弹出的系统设置里勾选 `CuaDriver`）：
   ```bash
   cua-driver permissions grant
   ```
3. 打开官方 `/Applications/Gemini.app`，登录你的 Google 账号（**不切换为 Task 也能直接用 Chat 模式**；如果你后续需要用 Task 模式读写文件夹，可在 `Gemini.app` 里点「任务 → 文件夹 → 添加新文件夹…」提前授权一个目录）。

### 第二步：安装本改造版 `gemini-app-delegate`

```bash
# 推荐用 uv 一键安装（如果没有 uv，先执行 brew install uv）
uv tool install --reinstall git+https://github.com/yfandragon/gemini-app-delegate.git
```

### 第三步：一键自检环境

确保 `Gemini.app` 处于打开状态（最小化或放在后台桌面都可以），在终端运行：

```bash
gemini-app-delegate doctor
```

看到 `"ok": true` 且 `ui_contract.ok` 为 `true`，就说明配置成功了！

---

## 小白常见使用场景（直接抄作业）

### 场景 1：日常问问题 / 写方案（纯后台 Chat 模式，最快、零弹窗）
不想打断当前工作窗口、也不想手动打开 `Gemini.app` 复制粘贴时，直接一行命令提问：
```bash
gemini-app-delegate run --prompt "用通俗易懂的话解释一下什么是反向代理"
```
> 后台自动完成输入与读取，**不抢屏幕焦点、不污染剪贴板**。

### 场景 2：围绕同一个话题多轮追问（`--session-key` 防串台）
给本次对话起一个名字（比如 `learn-k8s`），之后每次带同一个 `--session-key` 提问，都会精准续接 `Gemini.app` 里同一个对话，哪怕你中途自己切去看过别的聊天记录，它也会在后台自动切回来：
```bash
# 第 1 轮：开启并绑定到 learn-k8s 会话
gemini-app-delegate run --session-key learn-k8s --prompt "我准备学 Kubernetes，先记住我的基础：熟悉 Docker。"

# 第 2 轮：继续追问（自动续接同一会话，记住上一轮内容）
gemini-app-delegate run --session-key learn-k8s --prompt "基于我的基础，给我列一个 7 天学习计划"

# 查看当前所有绑定会话
gemini-app-delegate sessions
```
如果想在这个 `session-key` 下另起新话题，加 `--new-chat` 即可。

### 场景 3：让 Gemini 帮我读代码 / 审文档（`--context-path` 免文件夹授权）
想让 Gemini 帮你做 Code Review、排查报错、总结文档，又不想点 Task 模式的文件夹授权弹窗？用 `--context-path` 把文件或整个代码目录传给它：
```bash
# 传入单个文件或整个目录（可多次传 --context-path）
gemini-app-delegate run \
  --session-key code-review \
  --context-path ~/dev/my-app/src \
  --prompt "帮我梳理这个模块的核心流程，看看有没有明显 bug"
```
> **安全机制**：本地打包时会自动跳过 `.git`、`node_modules`、二进制文件以及 `.env`、`*.pem`、`*.key`、`secret` 等敏感文件，不会把密钥发出去。

### 场景 4：让 Gemini 直接修改本地文件（Task 模式 `--workdir`）
只有真的需要 Gemini 自己动手改本地文件或跑离线脚本写报告时，才传 `--workdir` 触发 Task 模式：
```bash
# 只读分析并写入结果文件
gemini-app-delegate run \
  --workdir ~/dev/my-app \
  --prompt "审查当前架构并输出重构建议" \
  --no-wait

# 允许直接修改工作目录内的目标文件
gemini-app-delegate run \
  --workdir ~/dev/my-app \
  --direct \
  --prompt "按 docs/spec.md 更新文案" \
  --no-wait

# 查询 / 等待 / 读取 Task 模式结果
gemini-app-delegate status <job_id>
gemini-app-delegate wait <job_id> --timeout 600
gemini-app-delegate read <job_id>
gemini-app-delegate jobs
```

---

## 接入 Orca / Claude Code / Codex / Antigravity / Cursor（MCP 手把手配置）

先查一下本机命令的完整路径（GUI 客户端往往不读你的 shell `PATH`，填完整路径最稳）：

```bash
which gemini-app-delegate
# 常见输出：/Users/你的用户名/.local/bin/gemini-app-delegate
```

### 1. 在 Orca（Bot 或客户端）中添加自定义 MCP
在 Orca **设置 > MCP 服务器 > 添加自定义服务器**：
- **名称**：随便起（例如 `gapp`）
- **类型**：运行命令（stdio）
- **可执行文件**：填上面 `which` 查到的完整路径（如 `~/.local/bin/gemini-app-delegate`）
- **参数**：`--mcp`

配置好后，在对话里直接说：
- `用 gapp 帮我解释下这段报错，session_key 用 debug-1`
- `用 gapp 读一下 ~/dev/my-app/src 目录（走 context_paths），帮我做个 code review`

### 2. 在 JSON 配置文件型客户端中接入
（适用于 `claude_desktop_config.json`、`.mcp.json`、Cursor MCP、Antigravity `mcp_config.json` 等）
```json
{
  "mcpServers": {
    "gapp": {
      "command": "/Users/你的用户名/.local/bin/gemini-app-delegate",
      "args": ["--mcp"]
    }
  }
}
```

### 常见问题（FAQ）
- **模型怎么选？**：默认**不会擅自替你切换模型**，你在 `Gemini.app` 里当前选了哪个模型（如 Pro / Flash），它就用哪个模型。
- **小号额度用完了会怎样？**：工具检测到限流提示后会返回 `QUOTA_LIMITED` 并标记不可自动重试，避免你的 Agent 死循环空耗，方便直接切回主模型继续干活。
- **为什么不建议开太多并发？**：内部已带 `dispatch.lock` 串行排队和 2 秒冷却间隔，保护账号不容易触发降级。

同时提供通用 Agent Skill（[`skills/gemini-app-delegate/SKILL.md`](skills/gemini-app-delegate/SKILL.md)），放进支持 Skill 的 Agent 即可自动按能力边界分流任务。

---

## 注意事项与免责声明

- **单窗口行为**：`Gemini.app` 只有单个主窗口，后台派单时会把该窗口切到新派的任务页（不会抢占你当前使用的其他 App 焦点）。如需彻底视觉隔离，可配合 `cua-driver` 的 `agent_display` 虚拟副屏使用。
- **合规说明**：本项目是非官方的本地 macOS 无障碍效率桥接工具，仅供个人单机合理使用自己已安装的官方 `Gemini.app`。不提取账号凭据、不逆向私有接口、不绕过安全沙箱，请遵守 Google 服务条款。

## 开源协议

[MIT](LICENSE)
