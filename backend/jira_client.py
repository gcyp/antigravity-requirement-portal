import mimetypes
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import httpx

from . import db
from .config import UPLOADS_DIR, config

# Match Jira URLs like:
# - https://jira.example.com/browse/PROJ-123
# - https://jira.example.com/projects/PROJ/issues/PROJ-101?filter=myopenissues
# - https://jira.example.com/issues/PROJ-101
# - https://jira.example.com/...?selectedIssue=PROJ-123
JIRA_BROWSE_URL_RE = re.compile(
    r"(https?://[^\s<>\"']+/browse/([A-Z][A-Z0-9_]+-\d+)(?:[^\s<>\"']*))",
    re.IGNORECASE,
)
JIRA_PROJECT_ISSUE_URL_RE = re.compile(
    r"(https?://[^\s<>\"']+/projects/[^/\s<>\"']+/issues/([A-Z][A-Z0-9_]+-\d+)(?:[^\s<>\"']*))",
    re.IGNORECASE,
)
JIRA_ISSUES_URL_RE = re.compile(
    r"(https?://[^\s<>\"']+/issues/([A-Z][A-Z0-9_]+-\d+)(?:[^\s<>\"']*))",
    re.IGNORECASE,
)
JIRA_SELECTED_URL_RE = re.compile(
    r"(https?://[^\s<>\"']+[?&]selectedIssue=([A-Z][A-Z0-9_]+-\d+)(?:[^\s<>\"']*))",
    re.IGNORECASE,
)

ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_JIRA_IMAGE_BYTES = 15 * 1024 * 1024
MAX_JIRA_IMAGES = 8


class JiraError(RuntimeError):
    pass


def extract_jira_refs(text: str) -> List[Dict[str, str]]:
    """Extract Jira issue URLs and keys from message text."""
    found: List[Dict[str, str]] = []
    seen_keys: set[str] = set()

    for pattern in (JIRA_BROWSE_URL_RE, JIRA_PROJECT_ISSUE_URL_RE, JIRA_ISSUES_URL_RE, JIRA_SELECTED_URL_RE):
        for match in pattern.finditer(text or ""):
            raw_url = match.group(1).rstrip(".,;:!?)]}，。；！？）】》")
            issue_key = match.group(2).upper()
            if issue_key in seen_keys:
                continue
            seen_keys.add(issue_key)
            parsed = urlparse(raw_url)
            base_url = f"{parsed.scheme}://{parsed.netloc}"
            # Preserve context path if Jira is hosted under a subpath before /browse/, /projects/, or /issues/
            for marker in ("/browse/", "/projects/", "/issues/"):
                if marker in parsed.path:
                    prefix = parsed.path.split(marker, 1)[0].rstrip("/")
                    if prefix:
                        base_url += prefix
                    break
            found.append(
                {
                    "base_url": base_url.rstrip("/"),
                    "key": issue_key,
                    "url": raw_url,
                }
            )
    return found


def classify_jira_issue_type(jira_type: str) -> Dict[str, str]:
    """Map Jira issue type name to portal req_type and tailored AI analysis strategy."""
    raw = (jira_type or "").strip()
    low = raw.lower()

    bug_keywords = ("bug", "defect", "缺陷", "故障", "问题", "报错", "异常", "fault", "incident")
    feature_keywords = ("story", "故事", "新功能", "需求", "feature", "epic", "史诗", "requirement", "新需求")
    ui_keywords = ("ui", "界面", "交互", "样式", "体验")

    if any(k in low for k in bug_keywords):
        return {
            "category": "bug",
            "req_type": "Bug修复",
            "label": f"缺陷/Bug修复（{raw or 'Bug'}）",
            "colleague_guidance": (
                "这是一条 **缺陷/Bug 类 Jira 单**。请按以下业务结构输出回复：\n"
                "- **一、问题现象与触发条件核实**（结合当前系统实际逻辑确认为何会出现此异常）\n"
                "- **二、修复方案与修复后预期表现**（用业务语言说明修完后界面/数据会如何正常表现）\n"
                "- **三、影响范围与重点回归验证场景**（列出测试验收时建议重点验证的 2~4 个场景）"
            ),
            "dev_guidance": (
                "这是一条 **缺陷/Bug 修复单**。请重点定位根因代码位置、触发条件、最小安全修复方案、边界防回归检查及验证用例。"
            ),
        }

    if any(k in low for k in feature_keywords):
        return {
            "category": "feature",
            "req_type": "新增功能",
            "label": f"新功能/需求（{raw or 'Story'}）",
            "colleague_guidance": (
                "这是一条 **新功能/需求类 Jira 单**。请按以下业务结构输出回复：\n"
                "- **一、现有相关功能现状**（当前系统已有基础及空白点）\n"
                "- **二、新功能业务方案**（新增界面/按钮/字段/操作步骤与预期效果）\n"
                "- **三、业务边界与待确认细节**（历史数据兼容、关联页面影响、需业务确认的规则）"
            ),
            "dev_guidance": (
                "这是一条 **新功能需求单**。请重点梳理新增模块/接口/数据结构、与现有架构的集成点、配置与兼容性设计、以及完整验收清单。"
            ),
        }

    req_type = "界面优化" if any(k in low for k in ui_keywords) else "功能修改"
    return {
        "category": "improvement",
        "req_type": req_type,
        "label": f"优化/任务调整（{raw or 'Task'}）",
        "colleague_guidance": (
            "这是一条 **功能优化/调整类 Jira 单**。请按以下业务结构输出回复：\n"
            "- **一、当前系统现状**（改造前界面或流程现状）\n"
            "- **二、优化前后变化说明**（调整后的展示/操作/导出或业务规则变化）\n"
            "- **三、影响范围与待确认事项**（兼容老配置/关联模块影响及待拍板细节）"
        ),
        "dev_guidance": (
            "这是一条 **功能优化/任务单**。请重点对比现有实现与目标行为，给出低侵入重构/调整点、兼容性保障与回归验证清单。"
        ),
    }


def map_jira_priority(jira_priority: str) -> str:
    low = (jira_priority or "").strip().lower()
    if any(k in low for k in ("highest", "blocker", "critical", "urgent", "紧急", "最高", "致命", "p0")):
        return "紧急"
    if any(k in low for k in ("high", "major", "高", "重要", "p1")):
        return "高"
    if any(k in low for k in ("low", "minor", "trivial", "低", "轻微", "p3", "p4")):
        return "低"
    return "中"


def clean_jira_wiki(text: str) -> str:
    """Convert common Jira Server wiki markup into clean Markdown."""
    if not text:
        return ""
    out = text.replace("\r\n", "\n")
    # {code:csharp}...{code} -> ```csharp ... ```
    out = re.sub(r"\{code(?::([a-zA-Z0-9_+#-]+))?[^}]*\}", lambda m: f"```{m.group(1) or ''}", out)
    out = out.replace("{code}", "```")
    out = out.replace("{noformat}", "```")
    # !image-2026-01-01.png|thumbnail! -> [截图附件: image-2026-01-01.png]
    out = re.sub(r"!([^!\n|]+)(?:\|[^!\n]*)?!", r"[截图附件: \1]", out)
    # Strip {color:...} tags
    out = re.sub(r"\{color(?::[^}]*)?\}", "", out)
    # h1. / h2. / h3. -> # / ## / ###
    out = re.sub(r"(?m)^h([1-4])\.\s*", lambda m: "#" * int(m.group(1)) + " ", out)
    return out.strip()


def _build_jira_client_kwargs() -> Dict[str, Any]:
    jc = config.get_jira_config()
    auth_type = jc["auth_type"]
    headers = {"Accept": "application/json"}
    kwargs: Dict[str, Any] = {
        "timeout": 20.0,
        "trust_env": False,
        "follow_redirects": True,
        "headers": headers,
    }
    if auth_type == "bearer":
        if not jc["token"]:
            raise JiraError("尚未配置 Jira PAT（Personal Access Token），请管理员到「系统设置 → Jira 集成」填写。")
        headers["Authorization"] = f"Bearer {jc['token']}"
    elif auth_type == "basic":
        if not jc["username"] or not jc["password"]:
            raise JiraError("尚未配置 Jira 账号和密码，请管理员到「系统设置 → Jira 集成」填写（或改用浏览器插件免密一键发送）。")
        kwargs["auth"] = (jc["username"], jc["password"])
    elif auth_type == "cookie":
        if not jc["cookie"]:
            raise JiraError("尚未配置 Jira Cookie，请管理员到「系统设置 → Jira 集成」填写。")
        headers["Cookie"] = jc["cookie"]
    else:
        raise JiraError(f"不支持的 Jira 鉴权类型：{auth_type}")
    return kwargs


async def fetch_jira_issue(issue_key: str, base_url: str = "") -> Dict[str, Any]:
    """Fetch issue fields, comments, and attachment descriptors from Jira Server/DC REST API v2."""
    jc = config.get_jira_config()
    eff_base = (base_url or jc["base_url"] or "").strip().rstrip("/")
    if not eff_base:
        raise JiraError("未配置 Jira 服务地址，请先在「系统设置 → Jira 集成」配置 Jira Base URL。")

    key = issue_key.strip().upper()
    api_url = f"{eff_base}/rest/api/2/issue/{key}"
    params = {
        "fields": "summary,description,issuetype,priority,status,reporter,assignee,comment,attachment,labels,components"
    }

    client_kwargs = _build_jira_client_kwargs()
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(api_url, params=params)
    except httpx.RequestError as exc:
        raise JiraError(f"无法连接到 Jira 服务（{api_url}）：{exc}") from exc

    if resp.status_code in (401, 403):
        raise JiraError(f"Jira 鉴权失败（HTTP {resp.status_code}），请检查后台 Jira 凭证或权限。")
    if resp.status_code == 404:
        raise JiraError(f"未在 Jira 中找到单号 {key}（HTTP 404），请确认单号存在且当前账号有查看权限。")
    if resp.status_code != 200:
        raise JiraError(f"Jira API 返回 HTTP {resp.status_code}：{resp.text[:300]}")

    try:
        raw = resp.json()
    except Exception as exc:
        raise JiraError("Jira 返回了非 JSON 内容（可能被重定向到了登录页，请检查鉴权方式或改用浏览器插件）。") from exc

    fields = raw.get("fields") or {}
    issue_type_name = ((fields.get("issuetype") or {}).get("name") or "").strip()
    priority_name = ((fields.get("priority") or {}).get("name") or "").strip()
    status_name = ((fields.get("status") or {}).get("name") or "").strip()
    reporter_name = ((fields.get("reporter") or {}).get("displayName") or "").strip()
    assignee_name = ((fields.get("assignee") or {}).get("displayName") or "").strip()
    summary = (fields.get("summary") or "").strip()
    description = clean_jira_wiki(fields.get("description") or "")

    comments_out: List[Dict[str, str]] = []
    if jc["fetch_comments"]:
        raw_comments = ((fields.get("comment") or {}).get("comments") or [])[-12:]
        for cm in raw_comments:
            body = clean_jira_wiki(cm.get("body") or "")
            if not body:
                continue
            author = ((cm.get("author") or {}).get("displayName") or "").strip()
            created = (cm.get("created") or "")[:16].replace("T", " ")
            comments_out.append({"author": author, "created": created, "body": body})

    attachments_out: List[Dict[str, Any]] = []
    if jc["fetch_attachments"]:
        for att in (fields.get("attachment") or []):
            fname = att.get("filename") or "image.png"
            mime = (att.get("mimeType") or "").lower()
            ext = Path(fname).suffix.lower()
            if mime.startswith("image/") or ext in ALLOWED_IMAGE_EXTS:
                attachments_out.append(
                    {
                        "filename": fname,
                        "content_url": att.get("content") or "",
                        "mime_type": mime or mimetypes.guess_type(fname)[0] or "image/png",
                        "size": int(att.get("size") or 0),
                    }
                )

    type_info = classify_jira_issue_type(issue_type_name)
    return {
        "key": key,
        "url": f"{eff_base}/browse/{key}",
        "base_url": eff_base,
        "summary": summary,
        "description": description,
        "issue_type": issue_type_name,
        "type_category": type_info["category"],
        "mapped_req_type": type_info["req_type"],
        "type_label": type_info["label"],
        "priority": priority_name,
        "mapped_priority": map_jira_priority(priority_name),
        "status": status_name,
        "reporter": reporter_name,
        "assignee": assignee_name,
        "labels": fields.get("labels") or [],
        "components": [c.get("name", "") for c in (fields.get("components") or []) if c.get("name")],
        "comments": comments_out,
        "image_attachments": attachments_out[:MAX_JIRA_IMAGES],
    }


async def download_jira_images_to_session(
    session_id: str,
    image_attachments: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Download Jira image attachments into local session upload dir and register in DB."""
    if not image_attachments:
        return []

    session_dir = UPLOADS_DIR / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    client_kwargs = _build_jira_client_kwargs()
    saved: List[Dict[str, Any]] = []

    async with httpx.AsyncClient(**client_kwargs) as client:
        for att in image_attachments[:MAX_JIRA_IMAGES]:
            url = (att.get("content_url") or "").strip()
            if not url:
                continue
            if att.get("size", 0) > MAX_JIRA_IMAGE_BYTES:
                continue
            try:
                resp = await client.get(url)
                if resp.status_code != 200 or not resp.content:
                    continue
                if len(resp.content) > MAX_JIRA_IMAGE_BYTES:
                    continue
            except Exception:
                continue

            orig_name = Path(att.get("filename") or "jira_image.png").name
            ext = Path(orig_name).suffix.lower()
            if ext not in ALLOWED_IMAGE_EXTS:
                ext = ".png"
            safe_name = f"jira_{uuid.uuid4().hex[:10]}{ext}"
            dest = (session_dir / safe_name).resolve()
            dest.write_bytes(resp.content)

            rec = db.create_attachment(
                session_id=session_id,
                filename=orig_name,
                stored_path=str(dest),
                mime_type=att.get("mime_type") or "image/png",
                size_bytes=len(resp.content),
            )
            saved.append(
                {
                    "id": rec["id"],
                    "filename": rec["filename"],
                    "stored_path": rec["stored_path"],
                    "mime_type": rec["mime_type"],
                    "url": f"/api/attachments/{rec['id']}",
                }
            )
    return saved


def format_jira_issue_context(issue: Dict[str, Any], user_extra_note: str = "") -> str:
    """Format a pulled Jira issue into structured Markdown stored in chat & passed to AI."""
    lines: List[str] = [
        f"### 已从 Jira 拉取需求单：[{issue['key']}] {issue['summary']}",
        "",
        f"- **Jira 链接**：{issue['url']}",
        f"- **单据类型（Type）**：`{issue['issue_type'] or '未标注'}` → 自动判定为 **{issue['mapped_req_type']}**",
        f"- **优先级**：{issue['priority'] or '默认'}（映射：{issue['mapped_priority']}） | **Jira 状态**：{issue['status'] or '-'}",
    ]
    if issue.get("reporter") or issue.get("assignee"):
        lines.append(
            f"- **报告人**：{issue.get('reporter') or '-'} | **经办人**：{issue.get('assignee') or '-'}"
        )
    if issue.get("components") or issue.get("labels"):
        meta_tags = []
        if issue.get("components"):
            meta_tags.append("模块：" + ", ".join(issue["components"]))
        if issue.get("labels"):
            meta_tags.append("标签：" + ", ".join(issue["labels"]))
        lines.append("- " + " | ".join(meta_tags))

    lines.append("")
    lines.append("#### 需求描述")
    lines.append(issue.get("description") or "（Jira 正文为空）")

    comments = issue.get("comments") or []
    if comments:
        lines.append("")
        lines.append(f"#### Jira 沟通评论记录（共 {len(comments)} 条）")
        for idx, cm in enumerate(comments, 1):
            header = f"**{idx}. {cm.get('author') or '成员'}** ({cm.get('created') or ''})"
            lines.append(f"{header}：\n{cm.get('body', '')}")
            lines.append("")

    extra = (user_extra_note or "").strip()
    if extra:
        lines.append("#### 附加说明")
        lines.append(extra)

    return "\n".join(lines).strip()


async def test_jira_connection(sample_issue_key: str = "") -> Dict[str, Any]:
    """Verify Jira connectivity and optionally test fetching a sample issue."""
    jc = config.get_jira_config()
    base_url = jc["base_url"]
    if not base_url:
        return {"connected": False, "message": "未配置 Jira 服务地址"}

    try:
        client_kwargs = _build_jira_client_kwargs()
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(f"{base_url}/rest/api/2/myself")
        if resp.status_code != 200:
            return {
                "connected": False,
                "message": f"Jira 鉴权/连接失败（HTTP {resp.status_code}）：{resp.text[:200]}",
            }
        me = resp.json()
        user_label = me.get("displayName") or me.get("name") or "已登录用户"
        result: Dict[str, Any] = {
            "connected": True,
            "user": user_label,
            "message": f"Jira 连接成功，当前账号：{user_label}",
        }
        if sample_issue_key.strip():
            # Allow user to paste either full URL or bare issue key
            refs = extract_jira_refs(sample_issue_key)
            key = refs[0]["key"] if refs else sample_issue_key.strip().upper()
            issue = await fetch_jira_issue(key, base_url=base_url)
            result["sample_issue"] = {
                "key": issue["key"],
                "summary": issue["summary"],
                "issue_type": issue["issue_type"],
                "mapped_req_type": issue["mapped_req_type"],
                "priority": issue["priority"],
                "comments_count": len(issue["comments"]),
                "images_count": len(issue["image_attachments"]),
            }
            result["message"] += f"；已成功读取 {issue['key']}（Type: {issue['issue_type']} → {issue['mapped_req_type']}，附件图 {len(issue['image_attachments'])} 张）"
        return result
    except Exception as exc:
        return {"connected": False, "message": str(exc)}
