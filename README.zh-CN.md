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

## 安装与验证

```bash
# 推荐用 uv 安装
uv tool install git+https://github.com/monkey-sking/gemini-app-delegate.git

# 或 pipx
pipx install git+https://github.com/monkey-sking/gemini-app-delegate.git

# 验证环境并刷新预授权目录列表
gemini-app-delegate doctor
gemini-app-delegate folders --refresh
```

---

## CLI 快速上手

```bash
# 1. 在项目目录内只读分析（自动挂载最窄授权目录，不污染 .gitignore）
gemini-app-delegate run \
  --workdir ~/dev/my-app \
  --context-file ~/dev/my-app/README.md \
  --prompt "审查当前架构并输出最小可行重构方案" \
  --no-wait

# 2. 允许直接修改项目目录内的目标文件
gemini-app-delegate run \
  --workdir ~/dev/my-app \
  --direct \
  --prompt "按 docs/spec.md 更新对应文案，完成后把改动清单写入结果文件" \
  --no-wait

# 3. 独立深度调研（自动选择安全默认交接目录）
gemini-app-delegate run \
  --prompt "对比 2026 年主流本地优先同步引擎，附一手参考链接" \
  --no-wait

# 4. 多目录协同（项目仓 + Downloads 素材）
gemini-app-delegate run \
  --workdir ~/dev/my-app \
  --folder ~/Downloads \
  --prompt "分析 ~/Downloads/data.csv 并在 ~/Downloads/out/ 生成可视化图表" \
  --no-wait

# 5. 查询状态 / 等待完成 / 读取结果（无锁，可并发）
gemini-app-delegate status <job_id>
gemini-app-delegate wait <job_id> --timeout 600
gemini-app-delegate read <job_id>
gemini-app-delegate jobs
```

---

## 接入 MCP（Claude Code / Codex / Antigravity / Cursor）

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

同时提供通用 Agent Skill（[`skills/gemini-app-delegate/SKILL.md`](skills/gemini-app-delegate/SKILL.md)），放进任意支持 Skill 的 Agent 即可自动按能力边界分流任务。

---

## 注意事项与免责声明

- **单窗口行为**：`Gemini.app` 只有单个主窗口，后台派单时会把该窗口切到新派的任务页（不会抢占你当前使用的其他 App 焦点）。如需彻底视觉隔离，可配合 `cua-driver` 的 `agent_display` 虚拟副屏使用。
- **合规说明**：本项目是非官方的本地 macOS 无障碍效率桥接工具，仅供个人单机合理使用自己已安装的官方 `Gemini.app`。不提取账号凭据、不逆向私有接口、不绕过安全沙箱，请遵守 Google 服务条款。

## 开源协议

[MIT](LICENSE)
