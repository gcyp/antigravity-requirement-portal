import asyncio
import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from . import db
from .config import BASE_DIR, DATA_DIR, PROMPTS_DIR, WORKTREES_DIR, config
from .jira_client import classify_jira_issue_type

ANTIGRAVITY_BRAIN_DIR = Path.home() / ".gemini" / "antigravity" / "brain"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)

ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text)


class AntigravityError(RuntimeError):
    pass


class AntigravityClient:
    """Client for Antigravity Desktop's official local ConversationService HTTP+JSON API."""

    def _endpoint_and_headers(self, method: str) -> Tuple[str, Dict[str, str]]:
        ls_addr, csrf_token = config.get_ls_credentials()
        if not ls_addr or not csrf_token:
            raise AntigravityError(
                "尚未获取到当前 Antigravity 桌面端的连接凭证（ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN）。"
                "请从 Antigravity 内启动本服务，或在后台「系统设置」中更新凭证。"
            )
        url = f"http://{ls_addr}/product.v1.ConversationService/{method}"
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf_token,
        }
        return url, headers

    async def _post(self, method: str, payload: Dict[str, Any], timeout: float = 15.0) -> Dict[str, Any]:
        url, headers = self._endpoint_and_headers(method)
        try:
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                resp = await client.post(url, headers=headers, json=payload)
        except httpx.RequestError as exc:
            raise AntigravityError(f"无法连接到本地 Antigravity 服务（{url}）：{exc}") from exc

        if resp.status_code != 200:
            body_preview = resp.text[:300]
            raise AntigravityError(
                f"Antigravity 接口 {method} 返回 HTTP {resp.status_code}：{body_preview}"
            )
        return resp.json()

    async def check_connection(self) -> Dict[str, Any]:
        ls_addr, csrf = config.get_ls_credentials()
        if not ls_addr or not csrf:
            return {
                "connected": False,
                "ls_address": ls_addr,
                "message": "未配置 Antigravity 连接凭证",
            }
        try:
            data = await self._post("ListConversations", {"pageSize": 1, "includeArchived": False}, timeout=5.0)
            return {
                "connected": True,
                "ls_address": ls_addr,
                "message": "已连接到当前 Antigravity 桌面端",
                "sample_count": len(data.get("conversations", [])),
            }
        except AntigravityError as exc:
            return {
                "connected": False,
                "ls_address": ls_addr,
                "message": str(exc),
            }

    async def list_conversations(self, max_pages: int = 3, include_archived: bool = True) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        page_token = ""
        for _ in range(max_pages):
            payload: Dict[str, Any] = {"pageSize": 100, "includeArchived": include_archived}
            if page_token:
                payload["pageToken"] = page_token
            data = await self._post("ListConversations", payload)
            convs = data.get("conversations", [])
            results.extend(convs)
            page_token = data.get("nextPageToken", "")
            if not page_token:
                break
        return results

    async def discover_antigravity_projects(self) -> List[Dict[str, Any]]:
        convs = await self.list_conversations(max_pages=3, include_archived=True)
        grouped: Dict[str, Dict[str, Any]] = {}
        for c in convs:
            meta = c.get("metadata") or {}
            pid = (meta.get("projectId") or "").strip()
            if not pid:
                continue
            ann = c.get("annotations") or {}
            state = c.get("state") or {}
            title = (ann.get("title") or state.get("summary") or "").strip()
            update_time = state.get("updateTime") or meta.get("createTime") or ""
            entry = grouped.get(pid)
            if not entry:
                entry = {
                    "project_id": pid,
                    "conversation_count": 0,
                    "last_update": update_time,
                    "sample_titles": [],
                }
                grouped[pid] = entry
            entry["conversation_count"] += 1
            if update_time > entry["last_update"]:
                entry["last_update"] = update_time
            if title and len(entry["sample_titles"]) < 5 and title not in entry["sample_titles"]:
                entry["sample_titles"].append(title[:80])

        items = list(grouped.values())
        items.sort(key=lambda x: x["last_update"], reverse=True)
        return items

    async def create_conversation(
        self,
        title: str,
        prompt_text: str,
        project_id: str = "",
        model: str = "pro",
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "title": title,
            "model": model or "pro",
            "tags": tags or ["req-portal"],
            "prompt": [{"text": prompt_text}],
        }
        if project_id:
            payload["projectId"] = project_id
        data = await self._post("CreateConversation", payload, timeout=30.0)
        return data.get("conversation") or data

    async def get_conversation(self, conversation_id: str) -> Dict[str, Any]:
        return await self._post("GetConversation", {"conversationId": conversation_id}, timeout=10.0)


agy_client = AntigravityClient()


def _format_attachments_md(attachments: List[Dict[str, Any]]) -> str:
    if not attachments:
        return ""
    lines = ["附带截图/文件（请使用 `read_file` 读取以下本地路径以查看详情）："]
    for idx, att in enumerate(attachments, 1):
        lines.append(f"- 附件 {idx}（{att.get('filename', 'image')}）：`{att.get('stored_path', '')}`")
    return "\n".join(lines)


ROLE_PROMPT_PROFILES: Dict[str, Dict[str, Any]] = {
    "BUSINESS": {
        "title": "面向业务/产品用户的只读需求方案助手",
        "audience": "业务/产品用户",
        "style_rules": [
            "4. **回复风格必须偏业务、通俗易懂且简洁明了**：",
            "   - 你的对话对象是 **非开发业务/产品用户**，请用**业务语言**描述（页面名称、按钮、表格列名、提示文案、操作步骤、数据展示、导出效果、业务规则）。",
            "   - **不要在回复中出现源码文件路径、代码行号、类名、方法名、ViewModel/DTO 名称、变量名、字段英文属性名或代码片段**（除非用户主动明确追问技术细节）。",
            "   - 把内部代码逻辑翻译成通俗的业务规则来解释，拒绝空话和重复复述用户原话。",
            "5. **推荐精炼结构（中文 Markdown）**：",
            "   - **一、当前系统现状**（现在界面/功能是怎么表现的）",
            "   - **二、拟调整的业务方案**（改完后的界面、流程、字段/报表效果）",
            "   - **三、影响范围与待确认事项**（是否影响其他页面/历史数据；有疑问列出 1~3 个简短问题）",
        ],
        "short_style": "面向业务/产品用户的通俗、简洁中文 Markdown 业务方案（不出现源码路径、类名、方法名等开发术语）",
        "footer": "请先用 `read_file` 核实项目真实文件，再用**面向业务/产品用户的通俗、精炼中文 Markdown** 给出方案，切勿输出代码路径和类名等开发术语。",
    },
    "QA": {
        "title": "面向测试/QA 工程师的只读需求与验收分析助手",
        "audience": "测试 / QA 工程师",
        "style_rules": [
            "4. **回复风格必须面向测试/QA、条理清晰、便于直接用例设计与验收**：",
            "   - 重点讲清**当前系统实际行为、触发条件、预期改动表现、边界/异常场景及回归测试点**。",
            "   - 不要堆砌大段底层代码实现，但**可以保留关键配置项、错误码、提示文案、日志关键词或接口名称**以便测试抓包/查日志定位。",
            "   - 语言简洁明了，优先用列表和表格，少废话。",
            "5. **推荐精炼结构（中文 Markdown）**：",
            "   - **一、现状与根因/规则核实**（系统当前真实逻辑与边界限制）",
            "   - **二、调整后的预期表现**（正常流程与异常提示变化）",
            "   - **三、重点测试与回归清单**（直接列出可执行的正常/边界/异常验证点）",
        ],
        "short_style": "面向测试/QA 的简洁中文 Markdown 方案（重点突出触发条件、预期表现、关键日志/错误码与可执行回归测试清单）",
        "footer": "请先用 `read_file` 核实项目真实文件，再用**面向测试/QA 的简洁中文 Markdown** 输出现状核实、预期表现与重点回归测试清单。",
    },
    "DEV": {
        "title": "面向开发/对接工程师的只读技术与接口分析助手",
        "audience": "同组开发 / 对接工程师",
        "style_rules": [
            "4. **回复风格必须面向开发/对接工程师，简洁明了、直接给干货（严禁啰嗦与空话）**：",
            "   - 直接基于项目真实 `.proto` / 源码 / 配置，给出**精确的接口名、RPC 方法名、请求与响应核心字段、调用顺序（步骤表/时序）、默认端口/配置项、关键类/文件路径与错误码**。",
            "   - 优先使用 **编号步骤 + 精简 Markdown 表格** 呈现接口与流程，让同组开发拿来就能直接联调对接，不要写泛泛而谈的背景废话。",
            "5. **推荐精炼结构（中文 Markdown）**：",
            "   - **一、接入前置与配置**（服务地址/端口、协议/Proto 文件路径、初始化/连接前提）",
            "   - **二、核心流程与接口调用顺序**（按步骤列出先后调用的 RPC/方法、入参要点、出参/状态判定）",
            "   - **三、关键字段与代码入口清单**（表格列出核心接口、请求/响应字段、对应源码路径）",
            "   - **四、异常/错误码与对接注意点**（断线重连、校验失败、超时或并发注意事项）",
        ],
        "short_style": "面向开发/对接工程师的简洁中文 Markdown 技术与接口文档（精确列出 RPC/接口名、调用顺序、关键字段、配置项、文件路径与异常注意点，直给干货）",
        "footer": "请先用 `read_file` 核实项目真实 `.proto`/源码/文档，再用**面向开发/对接工程师的简洁、干货中文 Markdown**（表格 + 步骤）输出精确接口、字段、调用流程与关键文件路径。",
    },
    "ARCHITECT": {
        "title": "面向技术负责人/架构师的只读方案与风险评审助手",
        "audience": "技术负责人 / 架构师",
        "style_rules": [
            "4. **回复风格必须面向技术负责人/架构师，聚焦架构边界、改动面与风险控制**：",
            "   - 精准列出涉及的**模块边界、核心改动文件路径、类/接口/协议变更、上下游依赖与历史数据兼容性**。",
            "   - 重点指出**并发/线程安全、性能瓶颈、回滚/降级风险与分阶段落地拆解**，表达凝练高效。",
            "5. **推荐精炼结构（中文 Markdown）**：",
            "   - **一、现有架构与改动范围**（核心模块、文件清单与职责边界）",
            "   - **二、推荐技术方案与接口/数据变更**（最小侵入改法、关键契约变化）",
            "   - **三、兼容性、风险与验证策略**（性能/并发/存量兼容风险及回归重点）",
        ],
        "short_style": "面向技术负责人/架构师的简洁中文 Markdown 架构评审方案（聚焦模块边界、改动文件清单、协议/兼容性风险与落地拆解）",
        "footer": "请先用 `read_file` 核实项目真实源码与文档，再用**面向技术负责人/架构师的凝练中文 Markdown** 给出架构改动范围、接口契约变化与风险评估。",
    },
}


def resolve_session_role(session: Dict[str, Any]) -> str:
    r = (session.get("response_role") or session.get("user_role") or "BUSINESS").strip().upper()
    return r if r in ROLE_PROMPT_PROFILES else "BUSINESS"


def build_plan_context_file(
    session: Dict[str, Any],
    messages: List[Dict[str, Any]],
) -> Path:
    """Write full multi-turn context into a UTF-8 Markdown file for role-adapted planning."""
    turn_id = uuid.uuid4().hex[:10]
    prompt_path = PROMPTS_DIR / f"plan_{session['id']}_{turn_id}.md"

    project_name = session.get("project_name", "")
    project_path = session.get("project_path", "")
    project_desc = (session.get("project_description") or "").strip()
    eff_role = resolve_session_role(session)
    profile = ROLE_PROMPT_PROFILES[eff_role]

    sections: List[str] = [
        f"# 角色与任务说明（{profile['title']}）",
        "",
        f"你正在为项目 **{project_name}**（本地路径：`{project_path}`）协助 **{profile['audience']}** 梳理需求、核实真实实现并输出方案。",
        "请严格遵守以下规则：",
        "1. **严格只读且直接用 `read_file` 核实**：下方已为你自动预置了项目的**目录结构概览**与**按问题关键词预定位的精确文件路径**，请直接调用 `read_file` 读取相关源码、`.proto`、配置、文档与截图附件来核实系统现状（确保内容 100% 真实准确、绝不编造）；**绝对不要调用任何终端/Shell/Bash 命令工具**，也**绝对不要调用子代理（`invoke_subagent` / `run_workflow` / `swarm`）或后台异步任务**，更不要修改、创建或删除任何文件。",
        "2. **一次性直接输出最终方案（严禁输出过渡提示）**：当前为单轮无交互输出模式，**绝不要输出「正在核实、稍后整理、请稍候」等中间进度语**（输出过渡语会导致会话直接提前结束！）。请先完成全部图片与源码核查，再一次性输出完整的最终方案。",
        "3. **先看图再核实系统现状**：如果对话中包含截图附件路径，请优先使用 `read_file` 查看图片内容，再结合源码确认当前页面/流程的真实行为。",
        *profile["style_rules"],
        "",
    ]

    if project_desc:
        sections.extend([
            "## 项目背景说明（管理员维护）",
            project_desc,
            "",
        ])

    proj_guidance = build_project_guidance_markdown(session.get("project_id") or "", stage="PLAN")
    if proj_guidance:
        sections.extend([proj_guidance, ""])

    query_text = "\n".join(
        m.get("content", "") for m in messages if m.get("role") == "user"
    )
    auto_index_md = build_workspace_file_index_markdown(project_path, query_text)
    if auto_index_md:
        sections.extend([auto_index_md, ""])

    if (session.get("jira_type") or "").strip() or (session.get("jira_key") or "").strip():
        type_info = classify_jira_issue_type(session.get("jira_type") or "")
        sections.extend([
            f"## Jira 单据类型专项分析策略（{session.get('jira_key') or ''} · {type_info['label']}）",
            type_info["colleague_guidance"],
            "",
        ])

    sections.append("## 对话记录")
    sections.append("")

    for idx, msg in enumerate(messages, 1):
        role_label = "用户（需求提出方）" if msg["role"] == "user" else "需求助手（上一轮回复）"
        sections.append(f"### 第 {idx} 条 - {role_label}")
        sections.append(msg.get("content", "").strip())
        att_md = _format_attachments_md(msg.get("attachments") or [])
        if att_md:
            sections.append("")
            sections.append(att_md)
        sections.append("")

    sections.append("---")
    sections.append(profile["footer"])

    prompt_path.write_text("\n".join(sections), encoding="utf-8")
    return prompt_path


def build_admin_refinement_context_file(
    req: Dict[str, Any],
    colleague_messages: List[Dict[str, Any]],
    refinements: List[Dict[str, Any]],
) -> Path:
    """Write developer-oriented context for Admin Review Console interactive refinement (P1)."""
    turn_id = uuid.uuid4().hex[:10]
    prompt_path = PROMPTS_DIR / f"refine_req{req['id']}_{turn_id}.md"

    project_name = req.get("project_name", "")
    project_path = req.get("project_path", "")
    project_desc = (req.get("project_description") or "").strip()

    sections: List[str] = [
        "# 角色与任务说明（管理员开发视角 · 只读技术方案深化）",
        "",
        f"你正在协助 **项目开发负责人（管理员）** 审核并深化需求单 **#{req['id']}（{req['title']}）** 的技术实施方案。",
        f"目标项目：**{project_name}**（本地路径：`{project_path}`）",
        f"需求类型：{req.get('req_type', '')} | 优先级：{req.get('priority', '')} | 提报人：{req.get('requester_name', '')}",
        "",
        "请严格遵守以下规则：",
        "1. **严格只读且直接用 `read_file` 核实**：下方已预置项目目录结构与按关键词预定位的文件路径，请直接调用 `read_file` 阅读相关源码与截图；**绝对不要调用任何终端/Shell/Bash 命令工具，也不要调用子代理（`invoke_subagent` / `run_workflow` / `swarm`）**，更不要修改、创建或删除任何项目文件。",
        "2. **一次性输出最终方案**：严禁输出「正在检索、稍后整理」等过渡进度语，请直接完成代码检索并在同一次回复中输出完整方案。",
        "3. **面向资深开发工程师回复（开发技术视角）**：",
        "   - 精准定位真实存在的文件路径、类名、方法名、ViewModel/Service/接口与行号范围。",
        "   - 给出可直接用于后续编码落地与 Review 的具体改法、数据结构/接口变更、边界异常处理、兼容性风险和自测验证点。",
        "3. 如果有截图附件，先调用 `read_file` 查看图片以核对 UI/报错细节。",
        "4. 输出清晰的中文 Markdown，可直接作为最终派发给 Antigravity 改代码的技术方案内容。",
        "",
    ]

    if project_desc:
        sections.extend(["## 项目背景说明", project_desc, ""])

    proj_guidance = build_project_guidance_markdown(req.get("project_id") or "", stage="REFINE")
    if proj_guidance:
        sections.extend([proj_guidance, ""])

    refine_query = "\n".join(
        [req.get("title") or "", req.get("plan_snapshot") or ""]
        + [r.get("content") or "" for r in refinements if r.get("role") == "admin"]
    )
    auto_index_md = build_workspace_file_index_markdown(project_path, refine_query)
    if auto_index_md:
        sections.extend([auto_index_md, ""])

    if (req.get("jira_key") or "").strip() or (req.get("jira_type") or "").strip():
        type_info = classify_jira_issue_type(req.get("jira_type") or "")
        sections.extend([
            "## 关联 Jira 信息与类型策略",
            f"- **Jira 单号**：{req.get('jira_key') or '-'} | **链接**：{req.get('jira_url') or '-'} | **原始 Type**：{req.get('jira_type') or '-'}",
            type_info["dev_guidance"],
            "",
        ])

    att_md = _format_attachments_md(req.get("attachments") or [])
    if att_md:
        sections.extend(["## 需求截图附件", att_md, ""])

    if req.get("requester_note"):
        sections.extend(["## 提报人补充说明", req["requester_note"].strip(), ""])

    sections.extend([
        "## 用户端已确认的业务方案快照",
        (req.get("plan_snapshot") or "").strip(),
        "",
    ])

    user_only = [m for m in colleague_messages if m["role"] == "user"]
    if user_only:
        sections.append("## 用户原始提问记录")
        for idx, m in enumerate(user_only, 1):
            sections.append(f"{idx}. {m.get('content', '').strip()}")
        sections.append("")

    if (req.get("refined_prompt") or "").strip():
        sections.extend([
            "## 当前「需求修饰器」草稿（管理员可编辑版本）",
            req["refined_prompt"].strip(),
            "",
        ])

    sections.append("## 管理员技术评审与改进对话")
    sections.append("")
    for idx, rf in enumerate(refinements, 1):
        who = "管理员（开发负责人）" if rf["role"] == "admin" else "Antigravity（技术方案助手）"
        sections.append(f"### 第 {idx} 轮 - {who}")
        sections.append(rf.get("content", "").strip())
        sections.append("")

    sections.append("---")
    sections.append("请结合真实源码响应管理员的最新一轮改进要求，给出精准、可落地的开发技术方案。")

    prompt_path.write_text("\n".join(sections), encoding="utf-8")
    return prompt_path


INTERIM_STUB_RE = re.compile(
    r"(正在核实|正在检索|正在查找|正在分析|正在读取|正在排查|稍后整理|稍后输出|稍后提供|稍后给出|请稍候|马上为您|让我先|我先查看|Waiting for )"
)


def _is_premature_interim_response(text: str, denied_actions: List[Dict[str, Any]]) -> bool:
    cleaned = (text or "").strip()
    if not cleaned:
        return True
    if denied_actions and len(cleaned) < 220 and "##" not in cleaned:
        return True
    if len(cleaned) < 180 and "##" not in cleaned and "\n-" not in cleaned and INTERIM_STUB_RE.search(cleaned):
        return True
    return False


async def _invoke_agy_plan_cli(
    project_path: Path,
    context_file: Path,
    short_prompt: str,
    model_override: str = "",
) -> Tuple[str, Dict[str, Any]]:
    """Shared resilient runner for `agy --mode plan --output-format json`. Returns (response_text, telemetry)."""
    if not project_path.exists() or not project_path.is_dir():
        raise AntigravityError(f"目标项目目录不存在：{project_path}")

    agy_bin = config.get("agy_binary", "agy")
    timeout_sec = int(config.get("plan_timeout_seconds", 300))
    selected_model = (model_override or config.get("default_plan_model") or "").strip()

    base_cmd = [
        agy_bin,
        "--mode",
        "plan",
        "--disable-slash-commands",
        "--output-format",
        "json",
        "--add-dir",
        str(DATA_DIR),
        "--print-timeout",
        f"{timeout_sec}s",
    ]
    if selected_model and selected_model not in ("pro", "flash", "flash_lite"):
        base_cmd.extend(["--model", selected_model])

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"

    async def _invoke_once(prompt_text: str, resume_conv_id: str = "") -> Tuple[int, str, str]:
        cmd = list(base_cmd)
        if resume_conv_id:
            cmd.extend(["--conversation", resume_conv_id])
        cmd.extend(["-p", prompt_text])
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(project_path),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except FileNotFoundError as exc:
            raise AntigravityError(f"未找到 agy CLI（配置路径：{agy_bin}），请检查后台设置。") from exc

        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec + 30)
        except asyncio.TimeoutError as exc:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            raise AntigravityError(f"方案生成超时（超过 {timeout_sec} 秒），请缩小需求范围或稍后重试。") from exc

        out = strip_ansi(stdout_b.decode("utf-8", errors="replace")).strip()
        err = strip_ansi(stderr_b.decode("utf-8", errors="replace")).strip()
        return proc.returncode or 0, out, err

    def _parse_cli_output(raw_out: str) -> Tuple[str, List[Dict[str, Any]], str, Dict[str, Any]]:
        empty_meta: Dict[str, Any] = {
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "total_tokens": 0,
            "turns": 1,
            "duration_seconds": 0.0,
        }
        if not raw_out:
            return "", [], "", empty_meta

        def _extract_obj(obj: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]], str, Dict[str, Any]]:
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            inp = int(usage.get("input_tokens") or 0)
            crd = int(usage.get("cache_read_tokens") or 0)
            outp = int(usage.get("output_tokens") or 0)
            thk = int(usage.get("thinking_tokens") or 0)
            tot = int(usage.get("total_tokens") or (inp + crd + outp))
            meta = {
                "input_tokens": inp,
                "cache_read_tokens": crd,
                "output_tokens": outp,
                "thinking_tokens": thk,
                "total_tokens": tot,
                "turns": max(1, int(obj.get("num_turns") or 1)),
                "duration_seconds": float(obj.get("duration_seconds") or 0.0),
            }
            return (
                (obj.get("response") or "").strip(),
                (obj.get("denied_actions") or []),
                (obj.get("conversation_id") or "").strip(),
                meta,
            )

        try:
            obj = json.loads(raw_out)
            if isinstance(obj, dict) and ("response" in obj or "status" in obj):
                return _extract_obj(obj)
        except json.JSONDecodeError:
            for line in reversed(raw_out.splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict) and ("response" in obj or "status" in obj):
                            return _extract_obj(obj)
                    except json.JSONDecodeError:
                        pass
        return raw_out, [], "", empty_meta

    def _merge_telemetry(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "input_tokens": int(a.get("input_tokens", 0)) + int(b.get("input_tokens", 0)),
            "cache_read_tokens": int(a.get("cache_read_tokens", 0)) + int(b.get("cache_read_tokens", 0)),
            "output_tokens": int(a.get("output_tokens", 0)) + int(b.get("output_tokens", 0)),
            "thinking_tokens": int(a.get("thinking_tokens", 0)) + int(b.get("thinking_tokens", 0)),
            "total_tokens": int(a.get("total_tokens", 0)) + int(b.get("total_tokens", 0)),
            "turns": int(a.get("turns", 0)) + int(b.get("turns", 0)),
            "duration_seconds": round(float(a.get("duration_seconds", 0.0)) + float(b.get("duration_seconds", 0.0)), 2),
        }

    rc, stdout, stderr = await _invoke_once(short_prompt)
    if rc != 0:
        detail = stderr or stdout or f"退出码 {rc}"
        raise AntigravityError(f"Antigravity 方案分析执行失败：{detail[:600]}")

    response_text, denied_actions, conv_id, telemetry = _parse_cli_output(stdout)

    # Auto-continue once if response is empty or only an interim progress stub
    if _is_premature_interim_response(response_text, denied_actions):
        print(
            f"[agy-plan] detected premature/empty response (len={len(response_text)}, "
            f"denied={len(denied_actions)}, conv={conv_id[:12]}), auto-continuing...",
            flush=True,
        )
        retry_prompt = (
            f"刚才的回复未完成（可能因输出了过渡提示、调用了异步子代理或触发受限终端命令而被中断）。"
            f"请务必自己直接调用只读文件读取/搜索工具完成对 {context_file} 及相关源码/截图的核查，"
            f"绝对不要调用终端命令或子代理，也不要再输出「正在核实、稍后整理」等过渡语，请直接在本次回复中一次性输出最终完整的中文 Markdown 方案。"
        )
        rc2, stdout2, stderr2 = await _invoke_once(retry_prompt, resume_conv_id=conv_id)
        if rc2 != 0 and conv_id:
            rc2, stdout2, stderr2 = await _invoke_once(retry_prompt, resume_conv_id="")
        if rc2 != 0:
            detail = stderr2 or stdout2 or f"退出码 {rc2}"
            raise AntigravityError(f"Antigravity 方案分析执行失败：{detail[:600]}")
        response_text, denied_actions, conv_id2, telemetry2 = _parse_cli_output(stdout2)
        telemetry = _merge_telemetry(telemetry, telemetry2)
        if conv_id2:
            conv_id = conv_id2
        stderr = stderr2 or stderr

    if not response_text or _is_premature_interim_response(response_text, denied_actions):
        if denied_actions:
            names = ", ".join(a.get("display_name") or a.get("action") or "tool" for a in denied_actions)
            raise AntigravityError(
                f"模型在只读分析时尝试调用了无交互模式下受限的工具（{names}），导致未产出完整方案。请重试或换用更明确的需求描述。"
            )
        if stderr:
            raise AntigravityError(f"Antigravity 未返回完整方案内容（详情：{stderr[:400]}）")
        raise AntigravityError("Antigravity 仅返回了中间状态提示而未产出完整方案，请重试一次。")

    # Enrich model name from transcript if CLI model was left as default
    resolved_model = selected_model
    if conv_id and not resolved_model:
        tr = parse_transcript_tokens(conv_id)
        if tr and tr.get("model"):
            resolved_model = tr["model"]

    telemetry["conversation_id"] = conv_id
    telemetry["model"] = resolved_model or "cli-default"
    return response_text, telemetry


async def run_plan_analysis(
    session: Dict[str, Any],
    messages: List[Dict[str, Any]],
) -> Tuple[str, Dict[str, Any]]:
    """Invoke `agy --mode plan` for role-adapted user planning."""
    project_path = Path(session["project_path"])
    context_file = build_plan_context_file(session, messages)
    eff_role = resolve_session_role(session)
    profile = ROLE_PROMPT_PROFILES[eff_role]
    short_prompt = (
        f"请先使用 read_file 读取需求分析上下文文件 {context_file} "
        f"（其中已自动附带项目目录结构、按关键词预定位的精确文件路径以及截图附件路径），然后直接调用 read_file 读取最相关的真实源码/文档/截图完成核实，最后一次性直接输出{profile['short_style']}。"
        f"重要约束：当前为单轮无交互只读模式，严禁调用任何终端/Shell/Bash 命令工具，严禁调用子代理（invoke_subagent），严禁输出「正在核实、稍后整理」等过渡语，严禁修改任何文件。"
    )
    proj = db.get_project(session.get("project_id") or "")
    proj_plan_model = (proj.get("default_plan_model") or "").strip() if proj else ""
    return await _invoke_agy_plan_cli(project_path, context_file, short_prompt, model_override=proj_plan_model)


async def run_admin_refinement(
    req: Dict[str, Any],
    colleague_messages: List[Dict[str, Any]],
    refinements: List[Dict[str, Any]],
    model_override: str = "",
) -> Tuple[str, Dict[str, Any]]:
    """Invoke `agy --mode plan` for admin developer-oriented refinement (P1)."""
    project_path = Path(req["project_path"])
    context_file = build_admin_refinement_context_file(req, colleague_messages, refinements)
    short_prompt = (
        f"请先使用 read_file 读取管理员技术评审上下文文件 {context_file} "
        f"（其中已自动附带项目目录结构、按关键词预定位的精确文件路径以及截图附件路径），然后直接调用 read_file 读取最相关的真实源码/文档/截图，按管理员最新改进要求一次性直接输出面向开发者的详细中文 Markdown 技术实施方案（包含精确的文件路径、类/方法改动、边界处理与验证点）。"
        f"重要约束：当前为单轮无交互只读模式，严禁调用任何终端/Shell/Bash 命令工具，严禁调用子代理（invoke_subagent），严禁输出「正在检索、稍后整理」等过渡语，严禁修改任何文件。"
    )
    return await _invoke_agy_plan_cli(project_path, context_file, short_prompt, model_override=model_override)


_cached_cli_models: List[Dict[str, str]] = []


async def list_cli_models(force_refresh: bool = False) -> List[Dict[str, str]]:
    """Query `agy models` to get available CLI models ({id, label}) for dropdowns."""
    global _cached_cli_models
    if _cached_cli_models and not force_refresh:
        return list(_cached_cli_models)

    agy_bin = config.get("agy_binary", "agy")
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"

    try:
        proc = await asyncio.create_subprocess_exec(
            agy_bin,
            "models",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout_b, _stderr_b = await asyncio.wait_for(proc.communicate(), timeout=30)
    except Exception:
        return list(_cached_cli_models)

    if proc.returncode != 0:
        return list(_cached_cli_models)

    raw = strip_ansi(stdout_b.decode("utf-8", errors="replace"))
    models: List[Dict[str, str]] = []
    seen_ids: set[str] = set()
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        low = stripped.lower()
        if low.startswith("usage:") or low.startswith("available") or low.startswith("fetching"):
            continue
        if "\t" in stripped:
            parts = [p.strip() for p in stripped.split("\t", 1)]
            model_id = parts[0]
            label = parts[1] if len(parts) > 1 and parts[1] else parts[0]
        else:
            model_id = stripped
            label = stripped
        if model_id and model_id not in seen_ids:
            seen_ids.add(model_id)
            models.append({"id": model_id, "label": label})

    if models:
        _cached_cli_models = models
    return list(_cached_cli_models)


def build_default_refined_prompt(
    project_name: str,
    project_path: str,
    requester_name: str,
    title: str,
    req_type: str,
    priority: str,
    requester_note: str,
    messages: List[Dict[str, Any]],
    plan_snapshot: str,
    attachments: List[Dict[str, Any]],
    tech_plan: str = "",
    jira_key: str = "",
    jira_url: str = "",
    jira_type: str = "",
    project_id: str = "",
    parent_request: Optional[Dict[str, Any]] = None,
) -> str:
    """Generate an editable, structured final execution prompt for Admin review."""
    user_msgs = [m["content"].strip() for m in messages if m["role"] == "user" and m.get("content", "").strip()]

    lines: List[str] = [
        f"# 需求修改任务：{title}",
        "",
        f"- **目标项目**：{project_name}（`{project_path}`）",
        f"- **需求类型**：{req_type} | **优先级**：{priority} | **提报人**：{requester_name}",
    ]
    if parent_request:
        status_map = {
            "PENDING_REVIEW": "待审核",
            "DISPATCHED": "已派发",
            "RUNNING": "执行中",
            "READY_FOR_ACCEPTANCE": "待验收",
            "COMPLETED": "已完成",
            "REJECTED": "已退回",
        }
        p_status = status_map.get(parent_request.get("status") or "", parent_request.get("status") or "")
        branch_hint = f"，分支：`{parent_request['git_branch']}`" if parent_request.get("git_branch") else ""
        lines.append(
            f"- **延续前序请求**：基于请求 **#{parent_request['id']}**（{parent_request.get('title', '')}，当前状态：{p_status}{branch_hint}）继续改进"
        )
    if jira_key or jira_url:
        type_suffix = f" | **Jira Type**：{jira_type}" if jira_type else ""
        lines.append(f"- **来源 Jira**：{jira_key or '-'}（{jira_url or '-'}）{type_suffix}")
    if requester_note.strip():
        lines.append(f"- **提报人补充说明**：{requester_note.strip()}")
    lines.append("")

    if attachments:
        lines.append("## 截图/附件（请先使用 `read_file` 查看）")
        for idx, att in enumerate(attachments, 1):
            lines.append(f"- 附件 {idx}（{att.get('filename', 'image')}）：`{att.get('stored_path', '')}`")
        lines.append("")

    if user_msgs:
        lines.append("## 原始需求沟通要点")
        for idx, txt in enumerate(user_msgs, 1):
            lines.append(f"{idx}. {txt}")
        lines.append("")

    lines.extend([
        "## 业务方已确认的功能方案（用户端）",
        plan_snapshot.strip(),
        "",
    ])

    if tech_plan.strip():
        lines.extend([
            "## 管理员确认的开发技术实施方案",
            tech_plan.strip(),
            "",
        ])

    if project_id:
        proj_guidance = build_project_guidance_markdown(project_id, stage="EXEC")
        if proj_guidance:
            lines.extend([proj_guidance, ""])

    lines.extend([
        "## 执行要求（管理员可在此补充技术约束/分支/规范）",
        "1. 请严格基于当前仓库真实代码实施上述方案，保持与项目现有架构和代码风格一致。",
        "2. 修改完成后，尽量执行对应的编译/构建/单元测试进行验证。",
        "3. 完成后请清晰列出：修改的文件清单、核心改动说明、验证结果及注意事项。",
    ])
    return "\n".join(lines)


def scan_local_projects(existing_paths: set[str]) -> List[Dict[str, Any]]:
    """Scan configured local code roots for candidate project directories."""
    roots = config.get("scan_roots", [])
    portal_path = str(BASE_DIR).lower()
    candidates: List[Dict[str, Any]] = []
    seen: set[str] = set()

    project_markers = {
        ".git",
        "package.json",
        "pyproject.toml",
        "requirements.txt",
        "CMakeLists.txt",
        "Makefile",
        "pom.xml",
        "go.mod",
        "Cargo.toml",
    }

    for root_str in roots:
        root = Path(root_str)
        if not root.exists() or not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            full_str = str(entry.resolve())
            lower_str = full_str.lower()
            if lower_str == portal_path or lower_str in seen:
                continue
            seen.add(lower_str)

            # Detect tech hints
            hints: List[str] = []
            try:
                child_names = {c.name for c in entry.iterdir()}
            except OSError:
                child_names = set()
            if ".git" in child_names:
                hints.append("Git")
            if any(n.endswith(".sln") or n.endswith(".csproj") for n in child_names):
                hints.append(".NET/C#")
            if "package.json" in child_names:
                hints.append("Node/Web")
            if "pyproject.toml" in child_names or "requirements.txt" in child_names:
                hints.append("Python")
            if "CMakeLists.txt" in child_names or "Makefile" in child_names:
                hints.append("C/C++/嵌入式")

            is_likely_project = bool(hints) or bool(child_names & project_markers)
            candidates.append(
                {
                    "name": entry.name,
                    "local_path": full_str,
                    "hints": hints,
                    "is_likely_project": is_likely_project,
                    "already_imported": lower_str in existing_paths,
                }
            )
    return candidates


# ---------------- Per-Project Prompts & Skills Helpers ----------------

def _parse_skill_frontmatter(skill_md_path: Path) -> Tuple[str, str]:
    name = skill_md_path.parent.name
    desc = ""
    try:
        text = skill_md_path.read_text(encoding="utf-8", errors="replace")[:4000]
        if text.startswith("---"):
            parts = text.split("---", 2)
            if len(parts) >= 3:
                fm = parts[1]
                m_name = re.search(r"^name:\s*(.+)$", fm, re.MULTILINE)
                if m_name:
                    name = m_name.group(1).strip().strip("\"'")
                m_desc = re.search(r"^description:\s*(.+)$", fm, re.MULTILINE)
                if m_desc:
                    desc = m_desc.group(1).strip().strip("\"'")
    except Exception:
        pass
    return name, desc


def discover_available_skills(project_path: str = "") -> List[Dict[str, Any]]:
    """Discover existing SKILL.md files in the project repo and local Antigravity directories."""
    roots: List[Tuple[str, Path]] = []
    if project_path:
        pp = Path(project_path)
        for rel in (".agents/skills", ".antigravity/skills", ".claude/skills", "skills"):
            roots.append(("项目仓库", pp / rel))

    home = Path.home()
    roots.append(("用户全局 Skill", home / ".gemini" / "antigravity" / "skills"))
    roots.append(("内置 Skill", home / ".gemini" / "antigravity" / "builtin" / "skills"))
    plugins_dir = home / ".gemini" / "config" / "plugins"
    if plugins_dir.exists() and plugins_dir.is_dir():
        try:
            for pdir in sorted(plugins_dir.iterdir()):
                if pdir.is_dir():
                    roots.append((f"插件({pdir.name})", pdir / "skills"))
        except OSError:
            pass

    found: List[Dict[str, Any]] = []
    seen_paths: set[str] = set()

    for scope_label, root in roots:
        if not root.exists() or not root.is_dir():
            continue
        try:
            for skill_file in sorted(root.glob("*/SKILL.md")):
                norm = str(skill_file.resolve())
                low = norm.lower()
                if low in seen_paths:
                    continue
                seen_paths.add(low)
                sname, sdesc = _parse_skill_frontmatter(skill_file)
                found.append(
                    {
                        "name": sname,
                        "description": sdesc,
                        "path": norm,
                        "scope": scope_label,
                    }
                )
        except OSError:
            continue
    return found


def build_project_guidance_markdown(project_id: str, stage: str = "PLAN") -> str:
    """Build project-specific Prompt + Custom Skills + Bound Skills markdown for PLAN / REFINE / EXEC."""
    if not project_id:
        return ""
    project = db.get_project(project_id)
    if not project:
        return ""

    blocks: List[str] = []

    if stage == "PLAN":
        custom_prompt = (project.get("plan_prompt") or "").strip()
        if custom_prompt:
            blocks.append("### 项目专属业务方案指导（管理员配置 · 请严格遵守）\n" + custom_prompt)
    elif stage == "REFINE":
        custom_prompt = (project.get("refine_prompt") or "").strip()
        plan_p = (project.get("plan_prompt") or "").strip()
        if custom_prompt:
            blocks.append("### 项目专属技术深化指导（管理员配置 · 请严格遵守）\n" + custom_prompt)
        elif plan_p:
            blocks.append("### 项目专属上下文约束（管理员配置）\n" + plan_p)
    elif stage == "EXEC":
        custom_prompt = (project.get("exec_prompt") or "").strip()
        if custom_prompt:
            blocks.append("### 项目专属编码与实施规范（管理员配置 · 请严格遵守）\n" + custom_prompt)
    elif stage == "RELEASE":
        custom_prompt = (project.get("release_prompt") or "").strip()
        if custom_prompt:
            blocks.append("### 项目专属版本打包与发版规则（管理员配置 · 请严格遵守）\n" + custom_prompt)

    # Project custom skills stored in portal
    skills = db.list_project_skills(project_id, enabled_only=True)
    matched_skills = []
    for sk in skills:
        st = (sk.get("stages") or "ALL").upper()
        if st == "ALL":
            matched_skills.append(sk)
        elif st == "PLAN" and stage in ("PLAN", "REFINE"):
            matched_skills.append(sk)
        elif st == "EXEC" and stage == "EXEC":
            matched_skills.append(sk)
        elif st == "RELEASE" and stage == "RELEASE":
            matched_skills.append(sk)

    if matched_skills:
        sk_lines = ["### 项目专属 Skill 规范（管理员已为本项目启用）"]
        for sk in matched_skills:
            desc = f"（{sk['description']}）" if sk.get("description") else ""
            sk_lines.append(f"#### Skill：{sk['name']}{desc}")
            content = (sk.get("content") or "").strip()
            if content:
                sk_lines.append(content)
            elif sk.get("file_path"):
                sk_lines.append(f"请先调用 `read_file` 读取 Skill 文档：`{sk['file_path']}`")
            sk_lines.append("")
        blocks.append("\n".join(sk_lines).strip())

    # Bound external SKILL.md files (repo or local Antigravity skills)
    bound_skills = project.get("bound_skills") or []
    valid_bound = [b for b in bound_skills if isinstance(b, dict) and (b.get("path") or "").strip()]
    if valid_bound:
        b_lines = ["### 本项目绑定的外部 Skill（如当前任务涉及对应领域，请先使用 `read_file` 读取并遵循）"]
        for b in valid_bound:
            bname = b.get("name") or Path(b["path"]).parent.name
            bdesc = f"：{b['description']}" if b.get("description") else ""
            b_lines.append(f"- **{bname}**{bdesc} → `{b['path']}`")
        blocks.append("\n".join(b_lines))

    if not blocks:
        return ""
    return "## 项目专属 Prompt 与 Skill 规范\n\n" + "\n\n".join(blocks)


# ---------------- Desktop Transcript Token Parser ----------------

def _parse_iso_ts(ts: str) -> Optional[float]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def parse_transcript_tokens(
    conversation_id: str,
    _visited: Optional[set[str]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Parse exact token telemetry from Antigravity's local `transcript.jsonl` for a conversation
    (recursively including any spawned subagent conversations).
    """
    cid = (conversation_id or "").strip()
    if not cid:
        return None
    visited = _visited if _visited is not None else set()
    if cid in visited:
        return None
    visited.add(cid)

    transcript_path = ANTIGRAVITY_BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl"
    if not transcript_path.exists() or not transcript_path.is_file():
        return None

    inp = crd = outp = thk = turns = 0
    models: List[str] = []
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None
    child_ids: List[str] = []

    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue

                ts = _parse_iso_ts(obj.get("created_at") or "")
                if ts is not None:
                    if first_ts is None or ts < first_ts:
                        first_ts = ts
                    if last_ts is None or ts > last_ts:
                        last_ts = ts

                if obj.get("type") == "PLANNER_RESPONSE":
                    turns += 1
                    inp += int(obj.get("input_tokens") or 0)
                    crd += int(obj.get("cache_read_tokens") or 0)
                    outp += int(obj.get("output_tokens") or 0)
                    thk += int(obj.get("thinking_tokens") or 0)
                    m = (obj.get("model") or "").strip()
                    if m and m not in models:
                        models.append(m)

                # Detect subagent conversationId if present in tool result content
                content_str = obj.get("content")
                if isinstance(content_str, str) and "conversationId" in content_str:
                    for match in re.findall(r'"conversationId"\s*:\s*"([0-9a-f-]{36})"', content_str, re.IGNORECASE):
                        if match != cid and match not in visited and match not in child_ids:
                            child_ids.append(match)
    except OSError:
        return None

    # Recursively aggregate subagent transcripts if any
    for child in child_ids:
        sub = parse_transcript_tokens(child, _visited=visited)
        if sub:
            inp += int(sub["input_tokens"])
            crd += int(sub["cache_read_tokens"])
            outp += int(sub["output_tokens"])
            thk += int(sub["thinking_tokens"])
            turns += int(sub["turns"])
            for m in (sub.get("model") or "").split(","):
                m = m.strip()
                if m and m not in models:
                    models.append(m)

    if turns == 0 and (inp + crd + outp) == 0:
        return None

    dur = round(max(0.0, (last_ts - first_ts)), 1) if (first_ts is not None and last_ts is not None) else 0.0
    return {
        "conversation_id": cid,
        "model": ", ".join(models) if models else "",
        "input_tokens": inp,
        "cache_read_tokens": crd,
        "output_tokens": outp,
        "thinking_tokens": thk,
        "total_tokens": inp + crd + outp,
        "turns": turns,
        "duration_seconds": dur,
    }


# ---------------- Smart Model Recommendation ----------------

_LIGHT_HINTS = ("冒号", "文字", "文案", "字号", "字体", "颜色", "间距", "对齐", "高度", "宽度", "提示", "标签", "标题", "图标", "隐藏", "去掉", "改名", "名称")
_HEAVY_HINTS = ("协议", "寄存器", "modbus", "跨模块", "重构", "架构", "ota", "升级", "数据库", "迁移", "导出", "曲线", "并发", "权限", "新模块", "新增页面", "订货号")


def recommend_exec_model(
    title: str = "",
    req_type: str = "",
    plan_snapshot: str = "",
    estimated_scope: str = "MEDIUM",
    project: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Recommend execution model tier (light / balanced / heavy) and model ID for a requirement."""
    preset_light = (config.get("model_preset_light") or "gemini-4-hydrogen-medium").strip()
    preset_balanced = (config.get("model_preset_balanced") or "gemini-4-carbon-medium").strip()
    preset_heavy = (config.get("model_preset_heavy") or "gemini-4-neon-high").strip()
    proj_default = ((project or {}).get("default_exec_model") or "").strip()

    scope = (estimated_scope or "MEDIUM").upper()
    combined = f"{title} {plan_snapshot[:1200]}".lower()
    rtype = (req_type or "").strip()

    tier = "balanced"
    reason = "常规单模块功能/缺陷，均衡模型性价比最优"

    if scope == "SMALL":
        tier = "light"
        reason = "提报人评估为「小改」，推荐轻量省钱档位"
    elif scope == "LARGE":
        tier = "heavy"
        reason = "提报人评估为「较大改动」，推荐复杂攻坚档位"
    else:
        heavy_hits = [k for k in _HEAVY_HINTS if k in combined]
        light_hits = [k for k in _LIGHT_HINTS if k in combined]
        if len(heavy_hits) >= 2 or (rtype in ("新增功能", "性能/重构") and (len(plan_snapshot) > 1500 or heavy_hits)):
            tier = "heavy"
            reason = f"涉及复杂/跨模块逻辑（{rtype or '高复杂度'}），推荐复杂攻坚档位"
        elif rtype == "界面优化" and not heavy_hits and len(plan_snapshot) < 1200:
            tier = "light"
            reason = "界面/样式类优化且范围聚焦，推荐轻量省钱档位"
        elif light_hits and not heavy_hits and len(plan_snapshot) < 900:
            tier = "light"
            reason = "文案/样式/单点微调类需求，推荐轻量省钱档位"
        elif rtype == "新增功能":
            tier = "balanced"
            reason = "常规新功能，推荐日常均衡档位（如跨多模块可切攻坚）"

    tier_model_map = {
        "light": preset_light,
        "balanced": preset_balanced,
        "heavy": preset_heavy,
    }
    recommended_model = tier_model_map[tier]

    # If project has a custom default_exec_model and scope wasn't explicitly overridden to SMALL/LARGE and tier is balanced
    if proj_default and scope == "MEDIUM" and tier == "balanced":
        recommended_model = proj_default
        reason = f"采用本项目专属默认实施模型（{proj_default}）"

    return {
        "recommended_tier": tier,
        "recommended_model": recommended_model,
        "reason": reason,
        "project_default_exec_model": proj_default,
        "presets": {
            "light": {"model": preset_light, "label": "轻量省钱", "hint": "文案/样式/单点微调"},
            "balanced": {"model": preset_balanced, "label": "日常均衡", "hint": "常规 Bug / 单模块功能"},
            "heavy": {"model": preset_heavy, "label": "复杂攻坚", "hint": "跨模块/协议/新功能"},
        },
    }


# ---------------- Automatic Read-Only Workspace File Index & Keyword Pre-Search ----------------

_SKIP_INDEX_DIRS = {
    ".git",
    ".vs",
    ".vscode",
    ".idea",
    ".playwright-mcp",
    "bin",
    "obj",
    "node_modules",
    "packages",
    "dist",
    "build",
    "out",
    "target",
    "__pycache__",
    ".venv",
    "venv",
    "graphify-out",
    "testresults",
    "logs",
    "tmp",
    "temp",
}

_INDEX_CODE_EXTS = {
    ".proto",
    ".cs",
    ".xaml",
    ".md",
    ".txt",
    ".json",
    ".yml",
    ".yaml",
    ".xml",
    ".resx",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".vue",
    ".py",
    ".go",
    ".java",
    ".c",
    ".cpp",
    ".h",
    ".hpp",
    ".sql",
    ".sln",
    ".csproj",
}

_CN_STOPWORDS = {
    "帮我", "整理", "一下", "什么", "怎么", "如何", "可以", "需要", "现在", "目前",
    "问题", "修改", "新增", "优化", "调整", "功能", "系统", "页面", "接口", "流程",
    "接入", "显示", "支持", "实现", "一下", "相关", "具体", "详细", "方案", "需求",
    "里面", "这个", "那个", "没有", "不能", "无法", "以及", "或者", "并且", "如果",
}

_DOMAIN_SYNONYMS: Dict[str, List[str]] = {
    "gprc": ["grpc", "proto"],
    "grpc": ["grpc", "proto"],
    "全站仪": ["全站仪", "station", "totalstation", "rts", "leica", "trimble", "prism"],
    "设站": ["设站", "station", "setup", "resection", "orient", "stationing", "后方交会", "已知点"],
    "通讯": ["protocol", "modbus", "grpc", "channel", "serial"],
    "协议": ["protocol", "proto", "modbus", "grpc", "register"],
    "曲线": ["curve", "plot", "chart"],
    "日志": ["log", "logs", "fault"],
    "多语言": ["lang", "resx", "i18n"],
    "休眠": ["sleep", "shutdown", "power", "generalsettings"],
    "工厂模式": ["factory", "factorymode"],
    "订货号": ["order", "partno", "productinfo", "deviceinfo"],
}


def _extract_search_keywords(query_text: str) -> List[str]:
    text = (query_text or "").strip()
    if not text:
        return []
    kws: List[str] = []
    seen: set[str] = set()

    def _add(w: str) -> None:
        w = w.strip().lower()
        if len(w) < 2 or w in _CN_STOPWORDS or w in seen:
            return
        seen.add(w)
        kws.append(w)

    # English / alphanumeric identifiers
    for tok in re.findall(r"[a-zA-Z][a-zA-Z0-9_-]{1,30}", text):
        low = tok.lower()
        if low in ("http", "https", "www", "com", "png", "jpg", "jpeg", "true", "false"):
            continue
        _add(low)
        if low in _DOMAIN_SYNONYMS:
            for syn in _DOMAIN_SYNONYMS[low]:
                _add(syn)

    # Domain Chinese triggers
    for trigger, syns in _DOMAIN_SYNONYMS.items():
        if trigger in text:
            _add(trigger)
            for syn in syns:
                _add(syn)

    # General Chinese phrases (2-4 chars)
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,10}", text):
        if len(chunk) <= 4:
            _add(chunk)
        else:
            # Extract overlapping 2-3 char sub-terms for longer Chinese clauses
            for size in (3, 2):
                for i in range(0, min(len(chunk) - size + 1, 10)):
                    sub = chunk[i : i + size]
                    if sub not in _CN_STOPWORDS:
                        _add(sub)

    return kws[:24]


def build_workspace_file_index_markdown(project_path: str, query_text: str = "") -> str:
    """
    Fast read-only Python pre-indexer for `agy --mode plan`:
    Provides exact file paths (directory overview + keyword-matched candidate files) so the model
    can directly call `read_file` without needing `glob`/`grep`/`run_command`.
    """
    root = Path(project_path or "")
    if not root.exists() or not root.is_dir():
        return ""

    import time as _time
    t0 = _time.monotonic()
    keywords = _extract_search_keywords(query_text)

    all_files: List[Tuple[Path, str]] = []
    top_dirs: List[str] = []
    proto_and_docs: List[str] = []

    try:
        for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_dir() and entry.name.lower() not in _SKIP_INDEX_DIRS:
                top_dirs.append(entry.name)
    except OSError:
        return ""

    for dirpath, dirnames, filenames in os.walk(root):
        if _time.monotonic() - t0 > 1.8:
            break
        dirnames[:] = [
            d for d in sorted(dirnames)
            if d.lower() not in _SKIP_INDEX_DIRS and not d.startswith(".git")
        ]
        dp = Path(dirpath)
        for fname in filenames:
            ext = Path(fname).suffix.lower()
            if ext not in _INDEX_CODE_EXTS:
                continue
            fpath = dp / fname
            try:
                rel = str(fpath.relative_to(root))
            except ValueError:
                continue
            all_files.append((fpath, rel))
            if ext in (".proto", ".sln", ".md") and len(proto_and_docs) < 60:
                proto_and_docs.append(str(fpath))
            if len(all_files) >= 2500:
                break
        if len(all_files) >= 2500:
            break

    if not all_files:
        return ""

    # Score candidate files by path match + lightweight content match
    scored: List[Tuple[int, str, List[str]]] = []
    content_scanned = 0

    for fpath, rel in all_files:
        rel_low = rel.lower()
        score = 0
        hits: List[str] = []
        for kw in keywords:
            if kw in rel_low:
                score += 15
                hits.append(kw)
        if fpath.suffix.lower() == ".proto" and any(k in ("grpc", "gprc", "proto") for k in keywords):
            score += 20
            if "proto" not in hits:
                hits.append(".proto")
        if fpath.suffix.lower() == ".md" and score > 0:
            score += 8

        # Scan content for likely files or up to budget (1.5s / 600 files)
        if keywords and content_scanned < 700 and (_time.monotonic() - t0) < 1.6:
            try:
                fsize = fpath.stat().st_size
                if 0 < fsize <= 200_000 and fpath.suffix.lower() not in (".sln", ".csproj", ".resx"):
                    content_scanned += 1
                    raw = fpath.read_text(encoding="utf-8", errors="ignore")
                    raw_low = raw.lower()
                    c_hits = 0
                    for kw in keywords:
                        if kw in raw_low:
                            score += 4
                            c_hits += 1
                            if kw not in hits:
                                hits.append(kw)
                    if c_hits >= 3:
                        score += 10
            except OSError:
                pass

        if score > 0:
            scored.append((score, str(fpath), hits[:5]))

    scored.sort(key=lambda x: (-x[0], len(x[1])))
    top_candidates = scored[:28]

    lines: List[str] = [
        "## 项目文件自动预索引（系统已只读扫描，请直接用 `read_file` 读取下方精确路径）",
        "",
        f"- **项目根目录**：`{root}`（共扫描到 {len(all_files)} 个源码/配置/文档文件）",
    ]
    if top_dirs:
        lines.append(f"- **一级子目录**：{', '.join(f'`{d}`' for d in top_dirs[:20])}")

    if top_candidates:
        lines.append("")
        lines.append("### 按当前问题关键词预定位的高相关文件（建议优先用 `read_file` 阅读）")
        for _sc, full_p, hits in top_candidates:
            hit_str = f"（命中：{', '.join(hits)}）" if hits else ""
            lines.append(f"- `{full_p}` {hit_str}")

    if proto_and_docs:
        shown_set = {p for _, p, _ in top_candidates}
        extra_docs = [p for p in proto_and_docs if p not in shown_set][:25]
        if extra_docs:
            lines.append("")
            lines.append("### 项目内其他 `.proto` / `.md` / `.sln` 关键索引文件")
            for p in extra_docs:
                lines.append(f"- `{p}`")

    return "\n".join(lines)


# ---------------- Release Packaging Prompt & Local Git Tag Helpers ----------------

def build_release_pack_prompt(
    release: Dict[str, Any],
    requests: List[Dict[str, Any]],
) -> str:
    """Build an editable Antigravity Desktop packaging prompt injecting project's release_prompt & RELEASE skills."""
    ver = release["version"]
    proj_name = release.get("project_name") or ""
    proj_path = release.get("project_path") or ""
    types_summary = {}
    for r in requests:
        t = (r.get("req_type") or "功能修改").strip()
        types_summary[t] = types_summary.get(t, 0) + 1
    types_str = "、".join(f"{k}×{v}" for k, v in types_summary.items()) or "无"

    lines: List[str] = [
        f"# 版本打包与发版准备任务：{proj_name} {ver}",
        "",
        f"- **目标项目**：{proj_name}（`{proj_path}`）",
        f"- **目标版本号**：`{ver}`",
        f"- **版本主题**：{release.get('title') or f'{ver} 版本发布'}",
        f"- **包含需求统计**：共 {len(requests)} 条（{types_str}）",
    ]
    if release.get("description"):
        lines.append(f"- **版本说明**：{release['description'].strip()}")
    if release.get("artifact_path"):
        lines.append(f"- **预期产物路径**：`{release['artifact_path']}`")
    lines.append("")

    if requests:
        lines.append("## 本次打包包含的需求清单")
        for r in requests:
            jira_s = f" [{r['jira_key']}]" if r.get("jira_key") else ""
            note_s = f" — {r['complete_note']}" if (r.get("complete_note") or "").strip() else ""
            lines.append(f"- **#{r['id']}**（{r.get('req_type') or '功能修改'}）{r['title']}{jira_s}{note_s}")
        lines.append("")

    guidance = build_project_guidance_markdown(release["project_id"], stage="RELEASE")
    if guidance:
        lines.extend([guidance, ""])

    lines.extend([
        "## 执行要求",
        f"1. 请按照上述项目版本打包规范，检查并更新项目中的版本号配置（目标版本：`{ver}`，例如 `.csproj` `<Version>` / `<InformationalVersion>` / `<AssemblyVersion>` / `<FileVersion>` 或 `package.json` 等）。",
        "2. 如项目规范要求更新变更日志（如 `CHANGELOG.md`），请按本次需求清单补充对应版本条目。",
        "3. 执行对应的编译 / 发布打包命令验证构建通过。",
        "4. **本地 Git 提交（必须调用指定 Skill）**：构建验证通过后，请先使用 `read_file` 读取并严格遵循 `/home/antigravity/.gemini/skills/git-commit-message/SKILL.md` 的规范，将本次版本打包及关联改动执行 `git add` 与 `git commit`（按该 Skill 规范编写规范的 Commit Message）。",
        "5. 请勿擅自 `git push` 到远程仓库；完成后清晰汇报：已修改的版本文件、构建/打包结果、产物输出路径、Git Commit Hash 与提交信息（本地 Git Tag 将由管理后台统一打标）。",
    ])
    return "\n".join(lines)


def get_git_repo_info(project_path: str) -> Dict[str, Any]:
    """Read-only git info (branch, short commit, latest tag, dirty status) for a local project directory."""
    import subprocess
    p = Path(project_path or "")
    if not p.exists() or not p.is_dir():
        return {"is_git": False, "branch": "", "commit": "", "latest_tag": "", "dirty": False, "error": "目录不存在"}

    def _run_git(args: List[str]) -> Tuple[int, str, str]:
        try:
            res = subprocess.run(
                ["git", *args],
                cwd=str(p),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
            return res.returncode, res.stdout.strip(), res.stderr.strip()
        except Exception as exc:
            return -1, "", str(exc)

    rc, out, _ = _run_git(["rev-parse", "--is-inside-work-tree"])
    if rc != 0 or out.lower() != "true":
        return {"is_git": False, "branch": "", "commit": "", "latest_tag": "", "dirty": False, "error": "非 Git 仓库"}

    _, branch, _ = _run_git(["rev-parse", "--abbrev-ref", "HEAD"])
    _, commit, _ = _run_git(["rev-parse", "--short", "HEAD"])
    _, latest_tag, _ = _run_git(["describe", "--tags", "--abbrev=0"])
    _, status_out, _ = _run_git(["status", "--porcelain"])
    return {
        "is_git": True,
        "branch": branch,
        "commit": commit,
        "latest_tag": latest_tag,
        "dirty": bool(status_out),
        "error": "",
    }


def create_local_git_tag(project_path: str, tag_name: str, message: str = "") -> Dict[str, Any]:
    """Create an annotated local Git tag safely (without pushing to remote)."""
    import subprocess
    tname = (tag_name or "").strip()
    if not tname or any(ch.isspace() for ch in tname):
        return {"ok": False, "error": "Tag 名称不能为空且不能包含空格"}
    info = get_git_repo_info(project_path)
    if not info.get("is_git"):
        return {"ok": False, "error": f"无法打 Tag：{info.get('error') or '目录不是有效的 Git 仓库'}"}

    p = Path(project_path)
    # Check if tag already exists
    chk = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", f"refs/tags/{tname}"],
        cwd=str(p),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=8,
    )
    if chk.returncode == 0:
        return {
            "ok": False,
            "error": f"本地 Git Tag `{tname}` 已存在，请更换版本号或手动处理旧 Tag。",
            "branch": info["branch"],
            "commit": info["commit"],
        }

    msg = (message or f"Release {tname}").strip()
    res = subprocess.run(
        ["git", "tag", "-a", tname, "-m", msg],
        cwd=str(p),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if res.returncode != 0:
        return {"ok": False, "error": f"git tag 执行失败：{res.stderr.strip() or res.stdout.strip()}"}

    return {
        "ok": True,
        "tag": tname,
        "branch": info["branch"],
        "commit": info["commit"],
        "dirty": info["dirty"],
    }


# ---------------- Experimental Branch / Worktree & Safe Merge Helpers ----------------

def _run_git_cmd(cwd: Path, args: List[str], timeout: int = 20) -> Tuple[int, str, str]:
    import subprocess
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except Exception as exc:
        return -1, "", str(exc)


def _slugify_branch_part(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9._-]+", "-", (text or "").strip()).strip("-.").lower()
    return s[:28]


def _list_git_branches(repo: Path) -> List[str]:
    rc, out, _ = _run_git_cmd(repo, ["for-each-ref", "--format=%(refname:short)", "refs/heads/"])
    if rc != 0 or not out:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _parse_dirty_status(repo: Path) -> List[Dict[str, str]]:
    rc, out, _ = _run_git_cmd(repo, ["status", "--porcelain"])
    if rc != 0 or not out:
        return []
    files: List[Dict[str, str]] = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        fpath = line[3:].strip()
        if fpath.startswith('"') and fpath.endswith('"'):
            fpath = fpath[1:-1]
        files.append({"status": code, "path": fpath})
    return files


def inspect_git_preflight(
    project_path: str,
    req: Dict[str, Any],
    active_running: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    repo = Path(project_path or "")
    if not repo.exists() or not repo.is_dir():
        return {"is_git": False, "error": "本地项目目录不存在"}
    rc, out, _ = _run_git_cmd(repo, ["rev-parse", "--is-inside-work-tree"])
    if rc != 0 or out.lower() != "true":
        return {"is_git": False, "error": "该项目目录不是 Git 仓库，仅支持直接修改"}

    _, cur_branch, _ = _run_git_cmd(repo, ["rev-parse", "--abbrev-ref", "HEAD"])
    _, cur_commit, _ = _run_git_cmd(repo, ["rev-parse", "--short", "HEAD"])
    branches = _list_git_branches(repo)
    dirty_files = _parse_dirty_status(repo)

    default_base = cur_branch if cur_branch in ("main", "master") else (
        "main" if "main" in branches else ("master" if "master" in branches else cur_branch)
    )

    jira_slug = _slugify_branch_part(req.get("jira_key") or "")
    title_slug = _slugify_branch_part(req.get("title") or "")
    suffix = f"-{jira_slug}" if jira_slug else (f"-{title_slug}" if title_slug else "")
    suggested_branch = f"exp/req-{req['id']}{suffix}"
    # Avoid collision if branch already exists
    if suggested_branch in branches:
        suggested_branch = f"{suggested_branch}-{uuid.uuid4().hex[:4]}"

    proj_slug = _slugify_branch_part(Path(project_path).name) or req.get("project_id", "proj")[:8]
    suggested_wt = str((WORKTREES_DIR / proj_slug / f"req-{req['id']}").resolve())

    running_list = active_running or []
    main_repo_busy = any((r.get("git_mode") or "DIRECT") in ("DIRECT", "BRANCH") for r in running_list)

    return {
        "is_git": True,
        "error": "",
        "current_branch": cur_branch,
        "current_commit": cur_commit,
        "default_base_branch": default_base,
        "branches": branches,
        "dirty": bool(dirty_files),
        "dirty_count": len(dirty_files),
        "dirty_files": dirty_files[:40],
        "suggested_branch": suggested_branch,
        "suggested_worktree_path": suggested_wt,
        "active_running_count": len(running_list),
        "main_repo_busy": main_repo_busy,
    }


def _copy_dirty_changes_to_worktree(main_repo: Path, wt_path: Path) -> Tuple[bool, str]:
    """Copy uncommitted tracked diff & untracked files from main_repo into wt_path without modifying main_repo."""
    import shutil
    import subprocess
    # 1. Tracked modifications (staged + unstaged relative to HEAD)
    diff_res = subprocess.run(
        ["git", "diff", "--binary", "HEAD"],
        cwd=str(main_repo),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
    )
    if diff_res.returncode == 0 and diff_res.stdout:
        apply_res = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "-"],
            cwd=str(wt_path),
            input=diff_res.stdout,
            capture_output=True,
            timeout=30,
        )
        if apply_res.returncode != 0:
            err = apply_res.stderr.decode("utf-8", errors="replace").strip()
            return False, f"复制未提交改动补丁到新工作树失败：{err}"

    # 2. Untracked non-ignored files
    rc_u, out_u, _ = _run_git_cmd(main_repo, ["ls-files", "--others", "--exclude-standard"])
    if rc_u == 0 and out_u:
        for rel in out_u.splitlines():
            rel = rel.strip()
            if not rel:
                continue
            src = main_repo / rel
            dst = wt_path / rel
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
    return True, ""


def prepare_request_git_isolation(
    req: Dict[str, Any],
    git_mode: str = "DIRECT",
    base_branch: str = "",
    branch_name: str = "",
    dirty_policy: str = "IGNORE_FROM_BASE",
    active_running: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Prepare branch or isolated git worktree before dispatching a change request.
    dirty_policy options:
      - IGNORE_FROM_BASE: (Worktree) branch cleanly from base_branch, leaving main dirty edits untouched
      - CARRY_COPY:       (Worktree) branch from HEAD and copy main dirty changes into the new worktree
      - CARRY_CHECKOUT:   (Branch) checkout -b directly from current HEAD carrying uncommitted changes
      - STASH_FIRST:      (Branch/Worktree) git stash push -u main dirty changes first, then branch from base_branch
    """
    import shutil
    mode = (git_mode or "DIRECT").strip().upper()
    if mode not in ("DIRECT", "WORKTREE", "BRANCH"):
        mode = "DIRECT"

    if mode == "DIRECT":
        return {
            "git_mode": "DIRECT",
            "git_base_branch": "",
            "git_branch": "",
            "git_worktree_path": "",
            "git_stash_ref": "",
            "git_merge_status": "",
        }

    repo = Path(req.get("project_path") or "")
    preflight = inspect_git_preflight(str(repo), req, active_running=active_running)
    if not preflight.get("is_git"):
        raise AntigravityError(preflight.get("error") or "目标项目不是 Git 仓库")

    cur_branch = preflight["current_branch"]
    target_base = (base_branch or preflight["default_base_branch"] or cur_branch).strip()
    if target_base not in preflight["branches"] and target_base != "HEAD":
        raise AntigravityError(f"基线分支 `{target_base}` 不存在")

    target_branch = (branch_name or preflight["suggested_branch"]).strip()
    if not target_branch or any(ch.isspace() for ch in target_branch):
        raise AntigravityError("新建分支名不能为空且不能包含空格")
    if target_branch in preflight["branches"]:
        raise AntigravityError(f"分支 `{target_branch}` 已存在，请更换分支名")

    dirty = preflight["dirty"]
    policy = (dirty_policy or "IGNORE_FROM_BASE").strip().upper()
    stash_ref = ""

    if mode == "WORKTREE":
        wt_path = Path(preflight["suggested_worktree_path"])
        if wt_path.exists():
            _run_git_cmd(repo, ["worktree", "remove", "--force", str(wt_path)])
            if wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)
        wt_path.parent.mkdir(parents=True, exist_ok=True)

        if dirty and policy == "ABORT_IF_DIRTY":
            raise AntigravityError("主工作区存在未提交改动，请先选择如何处理未提交代码后再创建工作树。")

        if dirty and policy == "STASH_FIRST":
            rc_s, _, err_s = _run_git_cmd(repo, ["stash", "push", "-u", "-m", f"agy-req-#{req['id']}-pre-worktree"])
            if rc_s != 0:
                raise AntigravityError(f"暂存主目录未提交代码失败：{err_s}")
            _, stash_ref, _ = _run_git_cmd(repo, ["rev-parse", "--short", "stash@{0}"])
            rc_w, _, err_w = _run_git_cmd(repo, ["worktree", "add", "-b", target_branch, str(wt_path), target_base], timeout=30)
            if rc_w != 0:
                _run_git_cmd(repo, ["stash", "pop"])
                raise AntigravityError(f"创建 Git Worktree 失败：{err_w}")
        elif dirty and policy == "CARRY_COPY":
            # Create worktree at HEAD so diff applies cleanly, then copy uncommitted edits
            rc_w, _, err_w = _run_git_cmd(repo, ["worktree", "add", "-b", target_branch, str(wt_path), "HEAD"], timeout=30)
            if rc_w != 0:
                raise AntigravityError(f"创建 Git Worktree 失败：{err_w}")
            ok_cp, err_cp = _copy_dirty_changes_to_worktree(repo, wt_path)
            if not ok_cp:
                _run_git_cmd(repo, ["worktree", "remove", "--force", str(wt_path)])
                _run_git_cmd(repo, ["branch", "-D", target_branch])
                raise AntigravityError(err_cp)
            target_base = cur_branch
        else:
            # IGNORE_FROM_BASE or clean repo
            rc_w, _, err_w = _run_git_cmd(repo, ["worktree", "add", "-b", target_branch, str(wt_path), target_base], timeout=30)
            if rc_w != 0:
                raise AntigravityError(f"创建 Git Worktree 失败：{err_w}")

        return {
            "git_mode": "WORKTREE",
            "git_base_branch": target_base,
            "git_branch": target_branch,
            "git_worktree_path": str(wt_path),
            "git_stash_ref": stash_ref,
            "git_merge_status": "PENDING",
        }

    # mode == "BRANCH" (in-place switch)
    if preflight.get("main_repo_busy"):
        raise AntigravityError("该项目主目录当前已有其他正在执行的 AI 任务，禁止原地切分支！请改用「新建工作树 (Worktree)」。")

    if dirty:
        if policy == "ABORT_IF_DIRTY":
            raise AntigravityError("主工作区存在未提交改动，请选择「带入新分支」或「先暂存(Stash)再切干净分支」。")
        if policy == "CARRY_CHECKOUT":
            if target_base != cur_branch:
                raise AntigravityError(
                    f"要把未提交代码带入新分支，基线分支必须保持为当前分支 `{cur_branch}`（不能跨分支切换到 `{target_base}`）；"
                    f"若要基于 `{target_base}` 创建，请选择「先暂存(Stash)」或使用「Worktree」。"
                )
            rc_b, _, err_b = _run_git_cmd(repo, ["checkout", "-b", target_branch])
            if rc_b != 0:
                raise AntigravityError(f"创建并切换分支失败：{err_b}")
        elif policy == "STASH_FIRST":
            rc_s, _, err_s = _run_git_cmd(repo, ["stash", "push", "-u", "-m", f"agy-req-#{req['id']}-pre-branch"])
            if rc_s != 0:
                raise AntigravityError(f"暂存未提交代码失败：{err_s}")
            _, stash_ref, _ = _run_git_cmd(repo, ["rev-parse", "--short", "stash@{0}"])
            rc_b, _, err_b = _run_git_cmd(repo, ["checkout", "-b", target_branch, target_base])
            if rc_b != 0:
                _run_git_cmd(repo, ["stash", "pop"])
                raise AntigravityError(f"切到 `{target_base}` 并新建分支失败：{err_b}")
        else:
            raise AntigravityError(f"原地新建分支在存在未提交代码时不支持策略 `{policy}`，请改用「带入新分支」「先暂存」或「Worktree」。")
    else:
        rc_b, _, err_b = _run_git_cmd(repo, ["checkout", "-b", target_branch, target_base])
        if rc_b != 0:
            raise AntigravityError(f"创建并切换分支失败：{err_b}")

    return {
        "git_mode": "BRANCH",
        "git_base_branch": target_base,
        "git_branch": target_branch,
        "git_worktree_path": "",
        "git_stash_ref": stash_ref,
        "git_merge_status": "PENDING",
    }


def build_git_isolation_prompt_prefix(
    git_mode: str,
    main_path: str,
    branch_name: str,
    worktree_path: str,
    base_branch: str,
) -> str:
    mode = (git_mode or "DIRECT").upper()
    if mode == "WORKTREE" and worktree_path:
        return (
            "## ⚠ 实验隔离工作树约束（最高优先级 · 必须严格遵守）\n"
            f"- 本需求已启用 **Git 独立工作树隔离**，专属分支：`{branch_name}`（基线分支：`{base_branch}`）。\n"
            f"- **你的全部代码读取、搜索、文件修改、编译构建与测试命令，必须在以下工作树目录中进行**：\n"
            f"  `{worktree_path}`\n"
            f"- **绝对不要**修改主仓库目录 `{main_path}` 中的任何文件！\n"
            f"- 完成后可在本分支提交本地 commit 或保留工作区改动等待验收，**切勿自行合并回 `{base_branch}` 或执行 `git push`**。\n\n---\n\n"
        )
    if mode == "BRANCH" and branch_name:
        return (
            "## ⚠ 实验分支约束（必须遵守）\n"
            f"- 本需求已切换至实验分支 **`{branch_name}`**（基线分支：`{base_branch}`）。\n"
            f"- 请仅在当前分支实施与验证改动，**切勿切换回其他分支、合并回 `{base_branch}` 或执行 `git push`**。\n\n---\n\n"
        )
    return ""


def get_request_git_diff_status(req: Dict[str, Any]) -> Dict[str, Any]:
    mode = (req.get("git_mode") or "DIRECT").upper()
    branch = (req.get("git_branch") or "").strip()
    base = (req.get("git_base_branch") or "").strip()
    wt = (req.get("git_worktree_path") or "").strip()
    if mode == "DIRECT" or not branch:
        return {"isolated": False, "mode": mode}

    target_dir = Path(wt) if (mode == "WORKTREE" and wt) else Path(req.get("project_path") or "")
    exists = target_dir.exists() and target_dir.is_dir()
    if not exists:
        return {
            "isolated": True,
            "mode": mode,
            "workspace_exists": False,
            "branch": branch,
            "base_branch": base,
            "worktree_path": wt,
            "merge_status": req.get("git_merge_status") or "",
            "merge_commit": req.get("git_merge_commit") or "",
        }

    dirty_files = _parse_dirty_status(target_dir)
    diff_stat = ""
    commits_ahead = 0
    if base:
        rc_c, out_c, _ = _run_git_cmd(target_dir, ["rev-list", "--count", f"{base}..{branch}"])
        if rc_c == 0 and out_c.isdigit():
            commits_ahead = int(out_c)
        rc_d, out_d, _ = _run_git_cmd(target_dir, ["diff", "--stat", f"{base}...{branch}"])
        if rc_d == 0:
            diff_stat = out_d

    return {
        "isolated": True,
        "mode": mode,
        "workspace_exists": True,
        "workspace_path": str(target_dir),
        "branch": branch,
        "base_branch": base,
        "worktree_path": wt,
        "dirty_count": len(dirty_files),
        "dirty_files": dirty_files[:30],
        "commits_ahead": commits_ahead,
        "diff_stat": diff_stat,
        "stash_ref": req.get("git_stash_ref") or "",
        "merge_status": req.get("git_merge_status") or "PENDING",
        "merge_commit": req.get("git_merge_commit") or "",
    }


def merge_request_experiment_branch(
    req: Dict[str, Any],
    target_branch: str = "",
    merge_strategy: str = "SQUASH",
    commit_message: str = "",
    cleanup: bool = True,
) -> Dict[str, Any]:
    """Safely commit uncommitted changes in experiment branch, merge back to target_branch, and clean up."""
    import shutil
    mode = (req.get("git_mode") or "DIRECT").upper()
    exp_branch = (req.get("git_branch") or "").strip()
    wt_path = Path(req.get("git_worktree_path") or "") if req.get("git_worktree_path") else None
    main_repo = Path(req.get("project_path") or "")

    if mode == "DIRECT" or not exp_branch:
        return {"ok": True, "merged": False, "message": "非分支/工作树隔离需求，无需合并"}

    work_dir = wt_path if (mode == "WORKTREE" and wt_path and wt_path.exists()) else main_repo
    if not work_dir.exists():
        raise AntigravityError(f"实验工作目录不存在：{work_dir}")

    # 1. If experiment workspace still has uncommitted changes, auto-commit them to exp_branch
    exp_dirty = _parse_dirty_status(work_dir)
    if exp_dirty:
        if mode == "BRANCH":
            _, on_branch, _ = _run_git_cmd(work_dir, ["rev-parse", "--abbrev-ref", "HEAD"])
            if on_branch != exp_branch:
                raise AntigravityError(f"主目录当前分支是 `{on_branch}`（而非 `{exp_branch}`）且存在未提交改动，请先手工处理。")
        _run_git_cmd(work_dir, ["add", "-A"])
        auto_msg = f"wip: auto-commit req#{req['id']} changes before merge"
        rc_c, out_c, err_c = _run_git_cmd(work_dir, ["commit", "-m", auto_msg])
        if rc_c != 0 and "nothing to commit" not in (out_c + err_c).lower():
            raise AntigravityError(f"提交实验分支未保存改动失败：{err_c or out_c}")

    # 2. Target branch to merge into
    branches = _list_git_branches(main_repo)
    tgt = (target_branch or req.get("git_base_branch") or "").strip()
    if not tgt:
        tgt = "main" if "main" in branches else ("master" if "master" in branches else "")
    if not tgt or tgt not in branches:
        raise AntigravityError(f"目标合并分支 `{tgt}` 不存在")
    if tgt == exp_branch:
        raise AntigravityError("目标分支与实验分支相同，无需合并")

    # 3. Check if exp_branch has anything new relative to target_branch
    rc_cnt, cnt_out, _ = _run_git_cmd(main_repo, ["rev-list", "--count", f"{tgt}..{exp_branch}"])
    if rc_cnt == 0 and cnt_out.isdigit() and int(cnt_out) == 0:
        # No code diff; still mark merged/cleaned if requested
        if cleanup:
            discard_request_experiment(req)
        return {
            "ok": True,
            "merged": False,
            "merge_commit": "",
            "target_branch": tgt,
            "message": f"实验分支 `{exp_branch}` 相对 `{tgt}` 无新增代码提交，已完成标记" + ("并清理临时环境。" if cleanup else "。"),
        }

    # 4. Protect any uncommitted edits in main_repo before switching & merging
    _, prev_main_branch, _ = _run_git_cmd(main_repo, ["rev-parse", "--abbrev-ref", "HEAD"])
    main_dirty = _parse_dirty_status(main_repo)
    main_stashed = False
    if main_dirty:
        rc_st, _, err_st = _run_git_cmd(main_repo, ["stash", "push", "-u", "-m", f"agy-merge-protect-req#{req['id']}"])
        if rc_st != 0:
            raise AntigravityError(f"合并前暂存主仓库未提交改动失败：{err_st}")
        main_stashed = True

    def _restore_main_on_fail() -> None:
        if prev_main_branch and prev_main_branch != "HEAD":
            _run_git_cmd(main_repo, ["checkout", prev_main_branch])
        if main_stashed:
            _run_git_cmd(main_repo, ["stash", "pop"])

    if prev_main_branch != tgt:
        rc_co, _, err_co = _run_git_cmd(main_repo, ["checkout", tgt])
        if rc_co != 0:
            _restore_main_on_fail()
            raise AntigravityError(f"切换到目标分支 `{tgt}` 失败：{err_co}")

    # 5. Merge
    strategy = (merge_strategy or "SQUASH").strip().upper()
    jira_tag = f"[{req['jira_key']}] " if req.get("jira_key") else ""
    final_msg = (commit_message or f"feat(req#{req['id']}): {jira_tag}{req['title']}").strip()

    if strategy == "SQUASH":
        rc_m, out_m, err_m = _run_git_cmd(main_repo, ["merge", "--squash", exp_branch], timeout=30)
        if rc_m != 0:
            _run_git_cmd(main_repo, ["reset", "--merge"])
            _restore_main_on_fail()
            raise AntigravityError(
                f"合并 `{exp_branch}` → `{tgt}` 发生代码冲突，已安全回滚主分支（工作树与实验分支均保留未删）。\n详情：{(err_m or out_m)[:400]}"
            )
        rc_mc, out_mc, err_mc = _run_git_cmd(main_repo, ["commit", "-m", final_msg])
        if rc_mc != 0 and "nothing to commit" not in (out_mc + err_mc).lower():
            _run_git_cmd(main_repo, ["reset", "--merge"])
            _restore_main_on_fail()
            raise AntigravityError(f"提交 Squash 合并结果失败：{err_mc or out_mc}")
    else:
        rc_m, out_m, err_m = _run_git_cmd(main_repo, ["merge", "--no-ff", exp_branch, "-m", final_msg], timeout=30)
        if rc_m != 0:
            _run_git_cmd(main_repo, ["merge", "--abort"])
            _restore_main_on_fail()
            raise AntigravityError(
                f"合并 `{exp_branch}` → `{tgt}` 发生代码冲突，已安全中止合并（工作树与实验分支均保留未删）。\n详情：{(err_m or out_m)[:400]}"
            )

    _, merge_commit, _ = _run_git_cmd(main_repo, ["rev-parse", "--short", "HEAD"])

    stash_note = ""
    if main_stashed:
        rc_pop, _, err_pop = _run_git_cmd(main_repo, ["stash", "pop"])
        if rc_pop != 0:
            stash_note = f"（注意：主仓库合入前自动 Stash 的改动在 `stash pop` 时与合入代码冲突，已保留在 `stash@{0}`，请手工执行 `git stash pop` 查看）"

    # 6. Cleanup temporary worktree & branch
    cleaned = False
    if cleanup:
        if mode == "WORKTREE" and wt_path and wt_path.exists():
            _run_git_cmd(main_repo, ["worktree", "remove", "--force", str(wt_path)])
            if wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)
        _run_git_cmd(main_repo, ["worktree", "prune"])
        _run_git_cmd(main_repo, ["branch", "-D", exp_branch])
        cleaned = True

    return {
        "ok": True,
        "merged": True,
        "target_branch": tgt,
        "merge_commit": merge_commit,
        "merge_strategy": strategy,
        "cleaned": cleaned,
        "stash_note": stash_note,
        "message": f"已成功合并 `{exp_branch}` → `{tgt}`（commit `{merge_commit}`）" + (" 并清理临时工作树/分支" if cleaned else "") + stash_note,
    }


def discard_request_experiment(req: Dict[str, Any]) -> Dict[str, Any]:
    """Remove temporary git worktree & delete experiment branch safely."""
    import shutil
    mode = (req.get("git_mode") or "DIRECT").upper()
    exp_branch = (req.get("git_branch") or "").strip()
    base_branch = (req.get("git_base_branch") or "").strip()
    wt_path = Path(req.get("git_worktree_path") or "") if req.get("git_worktree_path") else None
    main_repo = Path(req.get("project_path") or "")

    if mode == "WORKTREE" and wt_path and wt_path.exists():
        _run_git_cmd(main_repo, ["worktree", "remove", "--force", str(wt_path)])
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
    _run_git_cmd(main_repo, ["worktree", "prune"])

    if mode == "BRANCH" and exp_branch:
        _, cur, _ = _run_git_cmd(main_repo, ["rev-parse", "--abbrev-ref", "HEAD"])
        if cur == exp_branch:
            branches = _list_git_branches(main_repo)
            fallback = base_branch if base_branch in branches else ("main" if "main" in branches else ("master" if "master" in branches else ""))
            if fallback and fallback != exp_branch:
                if _parse_dirty_status(main_repo):
                    _run_git_cmd(main_repo, ["stash", "push", "-u", "-m", f"agy-discard-req#{req['id']}"])
                _run_git_cmd(main_repo, ["checkout", fallback])

    if exp_branch and exp_branch != base_branch:
        _run_git_cmd(main_repo, ["branch", "-D", exp_branch])

    return {"ok": True, "discarded_branch": exp_branch}
