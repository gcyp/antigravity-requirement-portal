# AI 协作与提交安全约束 (`AGENTS.md`)

本仓库中所有 AI 助手（Antigravity、Claude、Codex、Cursor 等）在修改代码、生成文档或执行 Git 操作时，必须严格遵守以下规则：

## 1. 提交前敏感信息强制检查（必须执行）

在执行任何 `git commit` 或 `git push` 之前，**必须**完成以下全部检查；任一项不通过时禁止提交：

1. **检查待提交文件清单**：运行 `git status` 与 `git diff --cached --name-only`，确认**绝不包含**以下目录或文件：
   - `data/`（含 `config.json`、`portal.db`、`uploads/`、`prompts/`、`skills/`、`worktrees/`）
   - `.env`、`.env.*`（仅允许 `.env.example`）
   - `.venv/`、`__pycache__/`、`*.db`、`*.sqlite*`、`*.zip`、`*.log`
2. **运行仓库敏感信息扫描脚本**：
   ```powershell
   python scripts/check_secrets.py --staged
   ```
   （全面扫描所有已跟踪文件时使用 `python scripts/check_secrets.py --all`。）
   若脚本报告任何匹配项（内网 IP、硬编码凭证、令牌前缀、私钥、本机用户路径或禁用文件），必须先脱敏或移出暂存区后再提交。
3. **检查 Git 提交作者信息**：确认当前仓库 `git config user.name` 与 `git config user.email` 为公开可用的开源身份，避免写入内网域账号或工号。

## 2. 编码与文档脱敏规范

- **禁止硬编码内网与真实环境信息**：不得在源码、HTML 占位符、注释、测试或文档中写入真实内网 IP/域名、真实 Jira/工单单号、公司或团队内部代号、真实员工姓名/工号及个人本地绝对路径。
- **统一使用中性示例**：
  - Jira 地址示例：`https://jira.example.com`
  - 单号示例：`PROJ-123`、`PROJ-101`
  - 局域网地址示例：`http://192.168.1.100:8765`
  - 本地路径示例：`D:\Projects\example-app`
- **凭证仅走运行时配置或环境变量**：所有密码、Token、Cookie、Session Secret、Antigravity `csrf_token` 等只能保存在 `.env`（不入库）或 `data/config.json`（不入库），代码默认值必须为空字符串或从环境变量读取。

## 3. 核心架构安全红线

- **阶段 1 只读隔离**：`backend/antigravity.py` 中用户端方案探讨必须保持只读计划模式（`agy --mode plan`），禁止擅自放开为可直接改写业务仓库代码的模式。
- **鉴权与隐私边界**：禁止绕过 `require_admin` / `require_user` 鉴权检查，禁止向非项目管理员暴露其他用户的对话或附件。
