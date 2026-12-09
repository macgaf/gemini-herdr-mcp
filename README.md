![gemini-herdr-mcp 架构图](assets/banner.jpg)

# gemini-herdr-mcp

专为 **Google Gemini App**（同时适配 macOS 端 **本地 MCP** 与跨端 **Cloud MCP**）打造的本机 [Herdr](https://herdr.dev/) MCP 服务端。项目完整覆盖并增强自 [frysquint/herdr-mcp](https://github.com/frysquint/herdr-mcp)（参见 [Glama 工具目录](https://glama.ai/mcp/servers/frysquint/herdr-mcp)），让 Gemini 能够直接发现、启动、编排本机 Herdr 工作区中的 `codex`、`claude`、`agy` 等终端编码 Agent，并读取输出或监听实时状态事件。

## 核心特性

- **零第三方依赖，纯标准库实现**：基于 Python 3.10+ 标准库编写，无需 `uv sync` 或虚拟环境下载外部包，彻底规避代理重签证书报错与 `.venv` 路径失效。
- **原生穿透 Gemini macOS 全局沙盒**：通过 `scripts/build_standalone.py` 打包为无外部目录依赖的单文件 `zipapp`（安装至 `/opt/homebrew/bin/gemini-herdr-mcp`），配合后台 `launchd` 宿主桥接服务（`/private/tmp/gemini-herdr-mcp-bridge-<uid>`），解决 Gemini App「本地 MCP」沙盒拦截用户目录（`status 126: Operation not permitted`）与拦截 `~/.config/herdr/herdr.sock` 的问题（参考 [Gemini for macOS Local MCP Guide](https://aitolocal.com/gemini-mac-guide)）。
- **100% 扁平化 Gemini 兼容 Schema**：全部 **44 个工具**严格剔除 Pydantic 常见的 `anyOf`、`oneOf`、`$defs` 与 `null` 联合类型，确保通过 Gemini MCP 工具 Schema 清洗校验，并完整标注 `readOnlyHint` 与 `destructiveHint` 权限提示。
- **单次调用完成面板绑定与复用（3 个高层宏工具）**：在原版 41 个原子工具基础上新增 `herdr_delegate_agent`（同名 Space 下 Agent 面板利旧/新建并投递读回）、`herdr_run_shell`（同名 Space 下独立 `gemini-shell` 标签页利旧/新建并带退出码执行脚本，不切分当前标签页）与 `agent_dispatch_and_read`，大幅减少客户端运行时确认次数。
- **双模传输（`stdio` + `Streamable HTTP` & OAuth 2.1）**：除桌面本地 `stdio` 外，内置符合 [Google Connected Apps MCP 指南](https://developers.google.com/connected-apps/mcp) 与 [OAuth 2.1 实现规范](https://developers.google.com/connected-apps/mcp/oauth?hl=zh-cn) 的 Streamable HTTP 服务端（支持 `.well-known` 发现、RFC 7591 动态客户端注册、PKCE `S256`、终端 6 位一次性动态 PIN 配对与标准 `HTTP 302` 回调，参见 [302 回调兼容性说明](https://github.com/naoyagamiai/gemini-spark-mcp-oauth-compat)）。
- **双通道取餐叫号器（`watch-agent` + `watch-shell`）与并发快慢隔离**：并发 `stdio` 总机消除单请求队头阻塞，宿主桥接将快查询与慢等待拆分至独立线程池并支持超时取消；Agent 事件毫秒级镜像至 `agents.json`（`watch-agent`），长耗时 Shell 脚本原子落盘至 `jobs/<job_id>.json`（`watch-shell`，超过 8s 自动优雅转后台监听），并对 MCP 回包做去重瘦身与字节封顶，彻底根治长会话断连与 `Something went wrong` 报错。

## 架构原理

```text
┌──────────────────────────────────────────────────────────────┐
│  Gemini App for macOS (全局沙盒进程 /bin/sh)                   │
│    └─> /opt/homebrew/bin/gemini-herdr-mcp --transport stdio  │
│          (单文件独立 zipapp，零源码目录读取依赖)                 │
└──────────────────────────────┬───────────────────────────────┘
                               │ /private/tmp/gemini-herdr-mcp-bridge-<uid>
                               │ (0700 原子 JSON IPC 队列，沙盒双向放行)
                               ▼
┌──────────────────────────────────────────────────────────────┐
│  macOS 宿主环境 launchd 守护进程 (gemini-herdr-mcp bridge)      │
│    ├─> HerdrCliRunner ──> /opt/homebrew/bin/herdr            │
│    └─> HerdrEventTap  ──> ~/.config/herdr/herdr.sock         │
└──────────────────────────────────────────────────────────────┘
```

当在普通终端、Claude Desktop 或 Cursor 等非沙盒宿主下运行时，`gemini-herdr-mcp` 会直接调用本机 `herdr` 与 `~/.config/herdr/herdr.sock`；当检测到自身处于 Gemini App 沙盒内无权直连套接字时，会自动无缝切换至 `launchd` 宿主桥接通道。

## 环境要求

- macOS（Apple Silicon 或 Intel）或 Linux
- [Herdr](https://herdr.dev/tui/docs/install/) `0.9+`（后台服务已通过 `herdr` 或 `herdr server` 启动）
- Python `3.10+`（推荐通过 Homebrew 安装 `/opt/homebrew/bin/python3`）

## 快速开始

### 方式一：接入 Gemini App「本地 MCP」（推荐，零延迟免公网隧道）

1. **在终端执行一键安装脚本**：
   ```bash
   git clone https://github.com/macgaf/gemini-herdr-mcp.git ~/projects/gemini-herdr-mcp
   cd ~/projects/gemini-herdr-mcp
   ./install.sh
   ```
   `install.sh` 会自动完成：
   - 将源码打包为单文件可执行包并写入 `/opt/homebrew/bin/gemini-herdr-mcp`（若不存在则回退至 `/usr/local/bin`）；
   - 执行 `xattr -cr` 清除 macOS 隔离/来源扩展属性并赋予 `755` 权限；
   - 生成并加载 `~/Library/LaunchAgents/com.macgaffin.gemini-herdr-mcp-bridge.plist` 开机自启桥接服务；
   - 运行 `gemini-herdr-mcp doctor` 自检；安装时默认只显示关键状态摘要，若需完整 JSON 诊断可执行 `INSTALL_VERBOSE=1 ./install.sh`。

2. **在 Gemini App 中添加自定义关联应用**：
   打开 Gemini App → **连接器 → 设置自定义的关联应用 → 本地 MCP**：
   - **Name**：`herdr`
   - **Command**：`/opt/homebrew/bin/gemini-herdr-mcp --transport stdio`

   点击 **Next** 保存后即可启用工具。

3. **导入配套 `herdr` Skill（推荐，启用同名 Space 绑定与会话对齐）**：
   因 Gemini App 的自定义 Skill 存储在云端账号中，安装脚本无法代为写入，请任选以下一种方式导入：
   - 打开 Gemini App → **设置 → Skills**，上传项目中的 [skills/herdr/SKILL.md](skills/herdr/SKILL.md)；
   - 或在 Gemini App 对话框中直接发送：`请帮我导入 ~/projects/gemini-herdr-mcp/skills/herdr/SKILL.md`。

### 方式二：接入 Gemini「Cloud MCP」（网页端与移动端通用）

适用于通过 [Gemini Connected Apps 自定义应用](https://support.google.com/gemini/answer/17209137?hl=en&co=GENIE.Platform%3DDesktop) 在 `gemini.google.com` 或手机端远程调用本机 Herdr：

1. **启动本地 Streamable HTTP + OAuth 2.1 服务**：
   ```bash
   /opt/homebrew/bin/gemini-herdr-mcp --transport http --port 8765
   ```
2. **暴露受信任的 HTTPS 端点**（以 Tailscale Funnel 为例）：
   ```bash
   tailscale funnel 8765
   ```
3. **在 Gemini Cloud MCP 中绑定**：
   - 完整控制端点：`https://<machine>.<tailnet>.ts.net/mcp`
   - 只读安全端点（可选）：`https://<machine>.<tailnet>.ts.net/mcp/readonly`
   - 若界面要求手动填写 OAuth 凭据，展开 **Advanced features** 填入终端打印的 `Pre-reg Client ID` 与 `Pre-reg Secret`；浏览器弹出配对页面时，输入终端实时输出的 **6 位一次性 PIN 码**点击 **Approve** 即可完成授权。

### 方式三：接入 Claude Desktop / Cursor 等通用 stdio 客户端

在对应客户端的 MCP 配置文件中添加：

```json
{
  "mcpServers": {
    "herdr": {
      "command": "/opt/homebrew/bin/gemini-herdr-mcp",
      "args": ["--transport", "stdio"]
    }
  }
}
```

## 命令行子命令与环境变量

### 常用子命令

```bash
# 默认启动 MCP 服务（支持 --transport stdio | http | streamable-http）
gemini-herdr-mcp --transport stdio

# 沙盒安全监听指定 Agent 面板状态镜像（到达 idle/done/blocked 立即退出，零 MCP 超时）
gemini-herdr-mcp watch-agent <pane_id_or_name> --after-ts <unix_ts>

# 沙盒安全监听指定后台 Shell 任务（脚本退出后毫秒级返回 exit_code 与输出，零 MCP 超时）
gemini-herdr-mcp watch-shell <job_id>

# 诊断本机 herdr 二进制、套接字状态、宿主桥接心跳、agents.json 镜像与 jobs/ 目录
gemini-herdr-mcp doctor

# 打印可直接粘贴的本地 MCP 与 Cloud MCP 配置模板
gemini-herdr-mcp print-config

# 以只读安全模式启动（仅暴露 20 个只读查询工具，隐藏并拦截所有写操作）
gemini-herdr-mcp --transport stdio --read-only
```

### 环境变量配置

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `HERDR_BIN_PATH` | 自动探测 `/opt/homebrew/bin/herdr` 等 | 指定 [Herdr CLI](https://herdr.dev/tui/docs/cli-reference/) 可执行文件路径 |
| `HERDR_SOCKET_PATH` | `<真实用户主目录>/.config/herdr/herdr.sock` | 覆盖 [Herdr Socket API](https://herdr.dev/tui/docs/socket-api/) 套接字路径 |
| `HERDR_SESSION` | 默认会话 | 指定连接的命名持久化 Herdr 会话（`herdr --session`） |
| `HERDR_MCP_MACHINE` | 空（本机） | 转发命令至已保存的远程 SSH 机器配置（`herdr --machine`，此模式下禁用本地实时事件流） |
| `HERDR_MCP_READ_ONLY` | `false` | 设为 `1` 或 `true` 时仅暴露只读工具 |
| `HERDR_MCP_TIMEOUT_MS` | `120000` | CLI 子命令默认超时时间（毫秒） |
| `HERDR_MCP_PORT` | `8765` | HTTP 模式监听端口 |
| `HERDR_MCP_PUBLIC_URL` | 自动根据反向代理头推导 | Cloud MCP 外部 HTTPS 根地址 |
| `HERDR_MCP_AUTH_SECRET` | 自动生成并持久化 | Cloud MCP 配对静态管理密钥（亦可直接作为静态 Bearer Token 调试） |

## 工具参考（共 44 个）

所有工具封装均严格遵循 [Herdr CLI Reference](https://herdr.dev/tui/docs/cli-reference/) 与 [Herdr Agent Automation](https://herdr.dev/tui/docs/agent-automation/) 规范：

| 分类 | 工具名 | 只读 | 破坏性 | 功能说明 |
| --- | --- | --- | --- | --- |
| **一键编排宏工具** | `herdr_delegate_agent` | 否 | 否 | 匹配项目同名 Space（缺失则停止提示），利旧空闲同类型 Agent 面板（忙碌则停止等待，不存在则自动分屏启动），单次调用完成投递与输出读取 |
| | `herdr_run_shell` | 否 | 否 | 匹配项目同名 Space（缺失则停止提示），利旧独立 `gemini-shell` 标签页内的空闲 Shell 面板（首次后台新建独立标签页而不切分当前标签页），执行脚本并返回精确 `exit_code` 与输出 |
| **服务与快照** | `herdr_status` | 是 | 否 | 检查本机 Herdr 客户端与服务端运行状态、协议版本及解析路径 |
| | `session_snapshot` | 是 | 否 | 获取包含工作区、标签页、面板、Agent 与布局焦点的完整实时快照 |
| **Agent 控制** | `agent_list` | 是 | 否 | 列出全部已识别 Agent（支持按 `workspace_id` 与 `kind` 过滤） |
| | `agent_get` | 是 | 否 | 按名称或 `pane_id` 查看单个 Agent 详情与生命周期状态 |
| | `agent_explain` | 是 | 否 | 解释 Herdr 对当前面板屏幕状态的规则匹配证据（[herdr agent explain](https://herdr.dev/tui/docs/cli-reference/)） |
| | `agent_read` | 是 | 否 | 读取 Agent 终端输出（默认 `recent-unwrapped` 合并软折行，适合读取长回复） |
| | `agent_start` | 否 | 否 | 在空闲交互式 Shell 面板中启动指定类型（`codex`、`claude`、`agy` 等）的 Agent 并命名 |
| | `agent_prompt` | 否 | 否 | 通过 Bracketed Paste 向空闲 Agent 提交提示词（支持 `wait=true` 等待完成；遇审批弹窗返回 `agent_blocked`） |
| | `agent_dispatch_and_read` | 否 | 否 | **组合工具**：一键提交提示词、等待稳定态并自动读回终端输出 |
| | `agent_wait` | 是 | 否 | 阻塞等待 Agent 进入 `idle`、`done`、`blocked` 或指定状态 |
| | `agent_send_keys` | 否 | 否 | 向 Agent 交互界面发送受校验的逻辑按键（如 `["esc"]`、`["ctrl+c"]`） |
| | `agent_rename` | 否 | 否 | 设置或清除 Agent 唯一名称 |
| | `agent_focus` | 否 | 否 | 将 Herdr 界面焦点切换至目标 Agent 并标记完成态已读 |
| **面板控制** | `pane_list` / `pane_get` | 是 | 否 | 列出或查看终端面板详情 |
| | `pane_layout` / `pane_process_info` | 是 | 否 | 查询面板几何尺寸（辅助决定向右或向下分屏）及前台进程/PID/CWD |
| | `pane_read` / `pane_wait_output` | 是 | 否 | 读取普通面板输出，或按字面量子串 / Rust 正则阻塞等待特定输出 |
| | `pane_split` | 否 | 否 | 向右或向下分屏创建新 Shell 面板（默认 `--no-focus` 不打断用户当前焦点） |
| | `pane_run` / `pane_send_text` / `pane_send_keys` | 否 | 否 | 在 Shell 面板执行命令、写入纯文本或发送按键 |
| | `pane_rename` | 否 | 否 | 修改或清空面板标题 |
| | `pane_close` | 否 | **是** | 关闭指定终端面板并终止其前台进程 |
| **工作区与标签** | `workspace_list` / `workspace_get` | 是 | 否 | 列出所有工作区及聚合 Agent 状态，或查看单个工作区 |
| | `workspace_create` / `workspace_focus` / `workspace_rename` | 否 | 否 | 创建、聚焦或重命名工作区 |
| | `workspace_close` | 否 | **是** | 关闭工作区及其内部所有面板进程 |
| | `tab_list` | 是 | 否 | 列出全部或指定工作区下的标签页 |
| | `tab_create` / `tab_focus` / `tab_rename` | 否 | 否 | 创建、切换或重命名标签页 |
| | `tab_close` | 否 | **是** | 关闭指定标签页及其下属面板 |
| | `worktree_list` / `worktree_create` | 是 / 否 | 否 | 列出或创建关联 Git Worktree 工作区 |
| **通知与事件** | `notification_show` | 否 | 否 | 在 Herdr 终端界面右上/右下等角落弹出 Toast 通知与提示音 |
| | `events_status` / `events_recent` / `events_wait` | 是 | 否 | 查看 [Herdr Socket API](https://herdr.dev/tui/docs/socket-api/) 实时事件流连接状态、轮询增量事件或按条件阻塞等待事件 |

## 目录结构与开发指南

```text
gemini-herdr-mcp/
├── bin/gemini-herdr-mcp          # 单文件独立可执行包 (zipapp)
├── scripts/build_standalone.py   # 将 src/ 打包为独立可执行文件的构建脚本
├── src/gemini_herdr_mcp/
│   ├── config.py                 # 真实用户目录反查与二进制/套接字自动发现
│   ├── cli_runner.py             # 支持取消中断的 Herdr CLI 子进程封装
│   ├── event_tap.py              # 非阻塞 Unix Socket 实时事件订阅缓冲器
│   ├── tools.py                  # 44 个扁平化 Gemini 兼容 Schema 工具实现
│   ├── workflows.py              # 同名 Space 匹配、Agent 面板与独立 Shell 标签页任务编排
│   ├── bridge.py                 # 快慢双池隔离宿主桥接、取消清理、Agent 与 Shell 状态镜像
│   ├── mcp_protocol.py           # JSON-RPC 2.0 路由、取消处理与回包去重瘦身
│   ├── stdio_server.py           # 并发非阻塞 stdio 传输层（零队头阻塞）
│   ├── oauth_provider.py         # OAuth 2.1 + PKCE (S256) + DCR 状态与令牌引擎
│   ├── http_server.py            # Streamable HTTP 与终端动态 PIN 配对服务
│   └── cli.py                    # 统一命令行入口 (serve / bridge / watch-agent / watch-shell / doctor)
├── skills/herdr/SKILL.md         # Gemini App 配套自定义技能定义（可直接在 Gemini 设置 → Skills 导入）
├── tests/                        # 单元与全链路联调测试套件
├── install.sh                    # macOS 一键安装二进制与 launchd 桥接服务
└── uninstall.sh                  # macOS 一键卸载脚本
```

修改 `src/gemini_herdr_mcp/` 下的源码后，执行以下命令即可运行测试并热更新本机安装与桥接守护进程：

```bash
# 1. 运行全量测试
python3 -m unittest discover -s tests -v

# 2. 重新打包更新 /opt/homebrew/bin/gemini-herdr-mcp 并重启 launchd 桥接服务
./install.sh
```

## 常见问题排查

- **Gemini 本地 MCP 启动报 `status 126: Operation not permitted`**：请确认 Command 填写的是 `/opt/homebrew/bin/gemini-herdr-mcp --transport stdio` 而非 `~/projects/...` 源码目录下的路径，且已在终端运行过 `./install.sh`（自动清理 `xattr` 属性）。
- **工具调用返回 `host_bridge_not_running`**：说明后台桥接守护进程未运行，执行 `./install.sh` 或检查 `/private/tmp/gemini-herdr-mcp-bridge-$(id -u)/bridge.log` 日志。
- **`herdr_status` 显示 `server: not running`**：在终端运行一次 `herdr`（或后台模式 `herdr server`）拉起 Herdr 守护进程即可，无需重启 MCP 服务。

## 卸载

```bash
./uninstall.sh
```

## 致谢（Acknowledgments）

本项目的主体工具集设计、Herdr CLI 调用封装思路、安全权限注解（`readOnlyHint` / `destructiveHint`）以及基于 Unix Socket 的实时事件流模型（Event Tap）均主要参考了 [frysquint/herdr-mcp](https://github.com/frysquint/herdr-mcp)，特此向原作者 `frysquint` 及 [Herdr](https://github.com/herdrdev/herdr) 团队致以诚挚感谢。在此基础上，本项目针对 Google Gemini App 的沙盒机制、扁平化工具 Schema 规范与 OAuth 2.1 连接协议进行了独立重构与扩展。

## License

基于 [MIT License](LICENSE) 开源发布。
