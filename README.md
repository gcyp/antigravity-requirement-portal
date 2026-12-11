# Antigravity 需求协作与审核平台 (`antigravity-requirement-portal`)

一个面向研发团队内部协作的 **「AI 需求探讨 + 开发者审核派发」两阶段工作台**，致力于消除小需求沟通中的“传话筒”内耗，让需求方与 AI 先把问题聊清，让开发者把精力留给更重要的业务与技术架构。

---

## 为什么做这个项目？

在日常研发中，产品、测试、实施或业务同事经常会提出大量细碎需求（页面文案调整、字段补充、逻辑确认、Bug 排查等）。很多时候，开发者不得不承担**“传话筒”**的角色：

1. 业务方描述模糊 → 开发者去翻源码核对现状 → 再转述给业务方确认；
2. 几轮来回沟通后才能明确改动范围 → 开发者被打断上下文去改几行代码。

**本项目的目标就是省掉这个中间传话环节**：
- **对需求方**：打开网页就能直接向对应项目的 AI 助手提需求、贴截图或丢入 Jira 链接，AI 自动只读检索代码并给出偏业务的方案与影响说明，支持多轮追问直到确认。
- **对开发者**：不需要在群里反复传话和翻代码解释现状，只需在管理审核台查看整理好的对话与方案、按需一键 AI 润色约束，确认无误后点击派发，即可在本地 **Antigravity** 桌面端自动拉起会话执行修改。

---

## 核心工作流与功能特性

```text
[需求方 / 浏览器插件]
   │  提需求 / Ctrl+V 截图 / 导入 Jira 单据
   ▼
[阶段 1 · 只读方案探讨] (agy --mode plan)
   │  仅检索源码、不修改业务仓库、不刷屏桌面会话列表
   │  支持多轮追问，生成业务可读的实施建议
   ▼
[需求方点击「提交修改请求」]
   ▼
[阶段 2 · 开发者审核台 (/admin)]
   │  查看上下文与截图 → AI 需求修饰器补充约束 → 选择执行模型档位
   │  支持 Git Worktree / 试验分支隔离、预检与一键合并/丢弃
   ▼
[派发到 Antigravity 桌面端] (ConversationService/CreateConversation)
   │  自动执行修改、同步状态、统计 Token 消耗、归档至版本发布管理
```

### 主要功能清单
- **两阶段安全隔离**：阶段 1 使用 `agy --mode plan` 只读探讨方案（内置并发排队控制）；只有经开发者审核通过后，阶段 2 才派发到桌面端修改代码。
- **Jira 无缝联动（两种方式）**：
  - **服务端直拉**：后台配置 Jira 地址与凭证（Basic / PAT / Cookie）后，聊天框粘贴 Jira 链接或单号即可自动提取标题、正文、Type、评论与图片附件。
  - **Chrome / Edge 浏览器插件免密推送**：在管理后台一键下载打包好的 `chrome-extension/` 插件，直接复用浏览器已有 Jira 登录态，一键推入聊天框或直通研发审核台。
- **项目级 Prompt 与 Skill 定制**：支持按项目配置检索范围约束、业务术语映射、技术架构索引及自定义 `SKILL.md`，让 AI 回答更贴合项目规范、更省 Token。
- **Git 隔离开发与发布管理**：派发前支持 Git 状态预检，可选创建独立分支或 Worktree 隔离改动，支持一键合并与版本发布清单打包。
- **用户与项目权限管理**：支持管理员分配可访问项目及“项目管理员”角色（仅可查看所管项目的对话记录），兼顾团队协作与隐私边界。
- **Token 消耗统计**：汇总规划与桌面执行阶段的 Token 使用明细，支持按项目/需求筛选与导出。

---

## 技术架构与目录说明

- **后端**：Python 3.10+ / FastAPI / SQLite (`backend/`)
  - `backend/main.py`：Web 服务、鉴权、用户端与管理端 REST API 入口
  - `backend/antigravity.py`：Antigravity CLI 调用、桌面端 `ConversationService` 通信、Git 隔离与上下文构建
  - `backend/jira_client.py`：Jira 单据解析、分类与附件抓取
  - `backend/queue_manager.py`：方案生成并发队列控制
  - `backend/db.py` / `backend/config.py`：SQLite 数据持久化与系统配置管理
- **前端**：原生 HTML / CSS / JS (`frontend/`)，零构建依赖，开箱即用
  - `frontend/index.html`、`frontend/static/colleague.js`：需求方对话工作台
  - `frontend/admin.html`、`frontend/static/admin.js`：开发者审核与管理后台
- **浏览器插件**：`chrome-extension/`（Manifest V3，支持 Chrome / Edge）
- **启动脚本**：`start.ps1` / `start.bat`

---

## 环境要求

- **操作系统**：Windows + PowerShell（后端本身为 Python FastAPI，也可按需在 Linux/macOS 参考 `start.ps1` 命令启动）
- **Python**：Python 3.10 及以上版本
- **AI 平台**：已安装并登录 **Antigravity** 桌面端及 `agy` CLI

---

## 部署与启动方式

### 方式一：通过 Antigravity 新建/打开项目部署（推荐，支持打开即自动启动）

本平台目前依托 **Antigravity** 运行。当你从 Antigravity 内启动本服务时，它会自动继承当前桌面端的 `ANTIGRAVITY_LS_ADDRESS` 与 `ANTIGRAVITY_CSRF_TOKEN` 环境变量，从而打通后台「审核通过并派发到 Antigravity」的能力。

你可以直接在 Antigravity 中打开或新建本项目工作区，让 Antigravity 协助安装依赖并运行 `.\start.ps1`；如果希望**每次打开 Antigravity 工作区时自动启动本网站**，可在项目本地创建 `.vscode/tasks.json`（该目录已在 `.gitignore` 中忽略，不会污染代码仓库）：

```json
{
  "version": "2.0.0",
  "tasks": [
    {
      "label": "Start Antigravity Requirement Portal",
      "type": "shell",
      "command": "powershell -ExecutionPolicy Bypass -File .\\start.ps1 -Port 8765",
      "isBackground": true,
      "problemMatcher": [],
      "presentation": {
        "reveal": "always",
        "panel": "dedicated"
      },
      "runOptions": {
        "runOn": "folderOpen"
      }
    }
  ]
}
```

> 首次配置后，若弹窗提示是否允许自动运行文件夹任务，选择 **Allow and Run**，以后每次在该项目窗口打开 Antigravity 时即可自动拉起服务并自动同步连接凭证。

### 方式二：手动终端启动

在项目根目录的 PowerShell 中执行（首次运行会自动创建 `.venv` 并安装 `requirements.txt`）：

```powershell
.\start.ps1
# 或指定端口：
.\start.ps1 -Port 8765
```

如需预设端口、默认管理员密码或 Jira 地址，可参考 [.env.example](.env.example) 配置环境变量。

启动后访问地址：
- **用户端**：`http://<你的内网IP>:8765/`
- **管理后台**：`http://<你的内网IP>:8765/admin`（首次默认密码：`admin123`，登录后请尽快在「系统与连接设置」修改）

---

## 首次使用配置（1 分钟）

1. 打开 `/admin` 登录管理后台。
2. 进入 **「多项目管理」**：
   - 首次启动会自动扫描本仓库上级目录中的项目目录（默认隐藏，可在「系统与连接设置」中修改扫描根目录）。
   - 点击 **「读取当前 Antigravity 项目列表」**，根据历史会话标题快速识别每个 `projectId`，一键绑定到对应的本地项目（绑定同时会自动对用户开放）。
   - 也可以手动添加本地项目并开启「对用户开放」开关。
3. 进入 **「用户与权限管理」**：
   - 手动创建或审核用户，并为其分配可访问的项目及是否设为「项目管理员」。
4. （可选）**配置 Jira 联动**：
   - 方式一：在后台「系统与连接设置」填写 Jira 地址与服务端凭证。
   - 方式二：在后台点击下载 `chrome-extension/` 插件压缩包，安装到 Chrome/Edge 后即可利用当前登录态一键推单（详情见 [chrome-extension/README.txt](chrome-extension/README.txt)）。
5. 如局域网内同事打不开网页，请以管理员身份在 PowerShell 放行端口：

```powershell
New-NetFirewallRule -DisplayName "Antigravity-Requirement-Portal" -Direction Inbound -Protocol TCP -LocalPort 8765 -Action Allow
```

---

## 扩展其他平台与 API 对接

虽然当前版本默认深度集成了 **Antigravity** 与 **Jira**，但整体核心流程（需求收集 → 只读方案分析 → 人工审核修饰 → 派发实施 → 状态/产物跟踪）是高度解耦的，你可以非常方便地进行二次开发或横向扩展：

- **接入其他 AI 编程工具或大模型 API**：
  - 参考 [backend/antigravity.py](backend/antigravity.py) 中的 `run_plan_analysis`、`_invoke_agy_plan_cli` 与 `AntigravityClient`，可将其替换为 Claude Code CLI、Codex CLI、OpenCode 或自定义 OpenAI 兼容 API 的规划/执行适配器。
- **对接其他需求管理 / 缺陷平台**：
  - 参考 [backend/jira_client.py](backend/jira_client.py) 与 [backend/main.py](backend/main.py) 中的 `/api/jira/import` 接口及 `chrome-extension/` 插件结构，可快速扩展接入禅道、飞书项目、PingCode、Linear、GitLab Issues、GitHub Issues 等平台。
- **接入外部系统与通知 Webhook**：
  - 可在 [backend/main.py](backend/main.py) 的提交审核（`/api/sessions/{session_id}/submit`）及状态变更节点挂载企业微信、钉钉、飞书或 Slack 机器人通知。

---

## 提交安全校验与 AI 协作规范

仓库内置了面向 AI 助手的约束文件 [AGENTS.md](AGENTS.md) 与提交前敏感信息检查脚本 [scripts/check_secrets.py](scripts/check_secrets.py)。二次开发或提交 PR 前，建议开启内置 Git `pre-commit` 钩子：

```powershell
git config core.hooksPath .githooks
```

每次 `git commit` 时会自动检查暂存区是否混入 `data/`、`.env`、内网 IP、硬编码凭证或本机用户路径；如需在本地追加私有敏感词（不入库），可创建 `.secrets-patterns.local`（每行一个正则表达式，已在 `.gitignore` 中忽略）。

---

## 需求反馈与交流（Issues）

本项目仍在持续演进中，**非常欢迎通过 GitHub Issues 进行沟通交流**：
- 希望支持新的 AI 工具 / 编程平台或外部 API 对接；
- 团队协作流程中的改进建议与功能需求；
- 部署或使用过程中遇到的问题与 Bug 反馈。

👉 前往提需求或交流：[GitHub Issues](https://github.com/gcyp/antigravity-requirement-portal/issues)

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
