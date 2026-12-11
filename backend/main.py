import asyncio
import base64
import hashlib
import hmac
import io
import mimetypes
import re
import shutil
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db
from .antigravity import (
    AntigravityError,
    agy_client,
    build_default_refined_prompt,
    build_git_isolation_prompt_prefix,
    build_release_pack_prompt,
    create_local_git_tag,
    discard_request_experiment,
    discover_available_skills,
    get_git_repo_info,
    get_request_git_diff_status,
    inspect_git_preflight,
    list_cli_models,
    merge_request_experiment_branch,
    parse_transcript_tokens,
    prepare_request_git_isolation,
    recommend_exec_model,
    scan_local_projects,
)
from .config import BASE_DIR, UPLOADS_DIR, config, get_lan_ips
from .jira_client import (
    JiraError,
    classify_jira_issue_type,
    clean_jira_wiki,
    download_jira_images_to_session,
    extract_jira_refs,
    fetch_jira_issue,
    format_jira_issue_context,
    map_jira_priority,
    test_jira_connection,
)
from .queue_manager import plan_queue

FRONTEND_DIR = BASE_DIR / "frontend"
STATIC_DIR = FRONTEND_DIR / "static"
ADMIN_COOKIE = "agy_portal_admin"
USER_COOKIE = "agy_portal_user"
TOKEN_TTL_SECONDS = 7 * 24 * 3600
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


# ---------------- Admin & User Auth Helpers ----------------

def _create_admin_token() -> str:
    secret = config.get("session_secret", "fallback-secret").encode("utf-8")
    exp = str(int(time.time()) + TOKEN_TTL_SECONDS)
    sig = hmac.new(secret, f"admin:{exp}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"adm.{exp}.{sig}"


def _verify_admin_token(token: Optional[str]) -> bool:
    if not token:
        return False
    secret = config.get("session_secret", "fallback-secret").encode("utf-8")
    parts = token.split(".")
    if len(parts) == 3 and parts[0] == "adm":
        _, exp_str, sig = parts
        msg = f"admin:{exp_str}"
    elif len(parts) == 2:
        # Backward compatibility with already-logged-in admin cookie
        exp_str, sig = parts
        msg = exp_str
    else:
        return False
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    expected = hmac.new(secret, msg.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _extract_admin_token(request: Request) -> Optional[str]:
    cookie_val = request.cookies.get(ADMIN_COOKIE)
    if cookie_val:
        return cookie_val
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok.startswith("adm."):
            return tok
    return None


def _is_admin_request(request: Request) -> bool:
    return _verify_admin_token(_extract_admin_token(request))


def require_admin(request: Request) -> None:
    if not _is_admin_request(request):
        raise HTTPException(status_code=401, detail="需要系统管理员登录")


def _create_user_token(user_id: str) -> str:
    secret = config.get("session_secret", "fallback-secret").encode("utf-8")
    exp = str(int(time.time()) + TOKEN_TTL_SECONDS)
    payload = f"usr:{user_id}:{exp}"
    sig = hmac.new(secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"usr.{user_id}.{exp}.{sig}"


def _verify_user_token(token: Optional[str]) -> Optional[str]:
    if not token:
        return None
    parts = token.split(".")
    if len(parts) != 4 or parts[0] != "usr":
        return None
    _, uid, exp_str, sig = parts
    try:
        exp = int(exp_str)
    except ValueError:
        return None
    if exp < int(time.time()):
        return None
    secret = config.get("session_secret", "fallback-secret").encode("utf-8")
    expected = hmac.new(secret, f"usr:{uid}:{exp_str}".encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    return uid


def _extract_user_token(request: Request) -> Optional[str]:
    hdr = request.headers.get("X-User-Token", "").strip()
    if hdr:
        return hdr
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok.startswith("usr."):
            return tok
    cookie_val = request.cookies.get(USER_COOKIE)
    if cookie_val:
        return cookie_val
    return None


def get_optional_user(request: Request) -> Optional[Dict[str, Any]]:
    uid = _verify_user_token(_extract_user_token(request))
    if not uid:
        return None
    user = db.get_user(uid)
    if not user or user.get("status") != "ACTIVE":
        return None
    return user


def require_user(request: Request) -> Dict[str, Any]:
    user = get_optional_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="请先登录已审核通过的用户账号")
    return user


def require_user_or_admin(request: Request) -> Dict[str, Any]:
    if _is_admin_request(request):
        return {"is_system_admin": True, "user": None}
    user = get_optional_user(request)
    if user:
        return {"is_system_admin": False, "user": user}
    raise HTTPException(status_code=401, detail="请先登录")


def _assert_project_assigned(user: Dict[str, Any], project_id: str) -> Dict[str, Any]:
    perm = db.get_user_project_permission(user["id"], project_id)
    if not perm or not perm.get("project_enabled"):
        raise HTTPException(status_code=403, detail="您尚未被分配该项目的访问权限，请联系管理员分配项目。")
    return perm


def _assert_session_access(user: Dict[str, Any], session: Dict[str, Any], write: bool = False) -> Dict[str, bool]:
    perm = db.get_user_project_permission(user["id"], session["project_id"])
    if not perm or not perm.get("project_enabled"):
        raise HTTPException(status_code=403, detail="您没有该项目的访问权限")
    is_owner = (session.get("user_id") == user["id"]) or (
        not session.get("user_id") and session.get("requester_name") == user["display_name"]
    )
    is_project_admin = bool(perm.get("is_project_admin"))
    if write:
        if not is_owner:
            raise HTTPException(status_code=403, detail="仅会话创建者本人可修改或继续发送该对话（项目管理员可只读查看）")
    else:
        if not (is_owner or is_project_admin):
            raise HTTPException(status_code=403, detail="无权查看其他用户的需求对话（仅项目管理员可查看项目下全部用户对话）")
    return {"is_owner": is_owner, "is_project_admin": is_project_admin, "can_edit": is_owner}


# ---------------- Background Sync Poller ----------------

def _sync_desktop_tokens_for_request(req: Dict[str, Any]) -> bool:
    """Read local Antigravity desktop transcript.jsonl for a dispatched request and upsert DESKTOP_EXEC token usage."""
    conv_id = (req.get("agy_conversation_id") or "").strip()
    if not conv_id:
        return False
    tr = parse_transcript_tokens(conv_id)
    if not tr or int(tr.get("total_tokens") or 0) <= 0:
        return False
    db.upsert_token_usage(
        stage="DESKTOP_EXEC",
        project_id=req.get("project_id") or "",
        user_id=req.get("user_id") or "",
        requester_name=req.get("requester_name") or "",
        session_id=req.get("session_id") or "",
        request_id=req["id"],
        folder_id=req.get("folder_id") or "",
        source_key=f"exec:{req['id']}:{conv_id}",
        conversation_id=conv_id,
        model=tr.get("model") or req.get("selected_model") or "",
        input_tokens=tr.get("input_tokens") or 0,
        cache_read_tokens=tr.get("cache_read_tokens") or 0,
        output_tokens=tr.get("output_tokens") or 0,
        thinking_tokens=tr.get("thinking_tokens") or 0,
        total_tokens=tr.get("total_tokens") or 0,
        turns=tr.get("turns") or 1,
        duration_seconds=tr.get("duration_seconds") or 0.0,
    )
    return True


async def _sync_single_request(req: Dict[str, Any]) -> Dict[str, Any]:
    conv_id = (req.get("agy_conversation_id") or "").strip()
    if not conv_id:
        return req
    try:
        _sync_desktop_tokens_for_request(req)
    except Exception:
        pass
    conv = await agy_client.get_conversation(conv_id)
    state = conv.get("state") or {}
    run_state = state.get("runState") or ""
    summary = state.get("summary") or ""
    update_time = state.get("updateTime") or ""

    new_status = req["status"]
    if run_state == "RUN_STATE_RUNNING":
        new_status = "RUNNING"
    elif run_state == "RUN_STATE_IDLE" and req["status"] in ("DISPATCHED", "RUNNING"):
        # Once Antigravity finishes running, mark as READY_FOR_ACCEPTANCE so admin can inspect diff
        if req["status"] == "RUNNING":
            new_status = "READY_FOR_ACCEPTANCE"
        else:
            # Dispatched and already idle (fast run): check if summary or update_time progressed
            if summary or update_time:
                new_status = "READY_FOR_ACCEPTANCE"

    updated = db.update_change_request(
        req["id"],
        status=new_status,
        agy_run_state=run_state,
        agy_summary=summary,
        agy_update_time=update_time,
    )
    if updated and new_status == "READY_FOR_ACCEPTANCE" and req["status"] != "READY_FOR_ACCEPTANCE":
        db.add_message(
            session_id=req["session_id"],
            role="system",
            content=f"Antigravity 已完成本轮代码修改（请求 #{req['id']}），当前进入「待验收」状态，等待管理员确认 Diff 后完成交付。",
            meta={"request_id": req["id"], "event": "ready_for_acceptance"},
        )
    return updated or req


async def _background_status_poller() -> None:
    while True:
        try:
            active_reqs = db.list_active_dispatched_requests()
            for req in active_reqs:
                try:
                    await _sync_single_request(req)
                except Exception:
                    pass
        except Exception:
            pass
        await asyncio.sleep(12)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    # On very first run, pre-populate projects from scan_roots (disabled by default for safety)
    if not db.list_projects(enabled_only=False):
        candidates = scan_local_projects(set())
        for c in candidates:
            db.upsert_project(
                name=c["name"],
                local_path=c["local_path"],
                description=", ".join(c["hints"]),
                enabled=False,
            )
    poller_task = asyncio.create_task(_background_status_poller())
    asyncio.create_task(list_cli_models(force_refresh=True))
    try:
        yield
    finally:
        poller_task.cancel()
        try:
            await poller_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Antigravity 需求协作与审核平台", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------- Page Routes ----------------

@app.get("/", response_class=HTMLResponse)
async def serve_colleague_page():
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/admin", response_class=HTMLResponse)
async def serve_admin_page():
    return FileResponse(FRONTEND_DIR / "admin.html")


# ---------------- Schemas ----------------

class CreateSessionIn(BaseModel):
    project_id: str
    requester_name: str = Field(default="", max_length=60)
    title: str = Field(default="新需求讨论", max_length=120)
    folder_id: str = Field(default="", max_length=80)


class UpdateSessionIn(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=120)
    folder_id: Optional[str] = Field(default=None, max_length=80)
    response_role: Optional[str] = Field(default=None, max_length=20)


class FolderCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    project_id: str = Field(default="", max_length=80)
    description: str = Field(default="", max_length=1000)
    created_by: str = Field(default="", max_length=60)


class FolderUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    project_id: Optional[str] = Field(default=None, max_length=80)
    description: Optional[str] = Field(default=None, max_length=1000)


class FolderChangeLogCreateIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)
    change_summary: str = Field(..., min_length=1, max_length=4000)
    author: str = Field(default="", max_length=60)
    status: str = Field(default="RECORDED", max_length=40)
    request_id: Optional[int] = None


class SendMessageIn(BaseModel):
    content: str = Field(..., min_length=1, max_length=20000)
    attachment_ids: List[str] = Field(default_factory=list)
    response_role: Optional[str] = Field(default=None, max_length=20)


class RetryPlanIn(BaseModel):
    response_role: Optional[str] = Field(default=None, max_length=20)


class SubmitRequestIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)
    req_type: str = Field(default="功能修改", max_length=40)
    priority: str = Field(default="中", max_length=20)
    estimated_scope: str = Field(default="MEDIUM", max_length=20)
    requester_note: str = Field(default="", max_length=4000)
    folder_id: Optional[str] = Field(default=None, max_length=80)
    submit_mode: str = Field(default="AUTO", max_length=24)  # AUTO | UPDATE_PENDING | CREATE_NEW
    target_request_id: Optional[int] = None


class AdminLoginIn(BaseModel):
    password: str


class ProjectUpsertIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    local_path: str = Field(..., min_length=1, max_length=500)
    antigravity_project_id: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=2000)
    enabled: bool = True


class ProjectPatchIn(BaseModel):
    name: Optional[str] = None
    local_path: Optional[str] = None
    antigravity_project_id: Optional[str] = None
    description: Optional[str] = None
    enabled: Optional[bool] = None
    default_plan_model: Optional[str] = None
    default_exec_model: Optional[str] = None


class ImportLocalIn(BaseModel):
    items: List[Dict[str, Any]]


class UpdateRequestDraftIn(BaseModel):
    title: Optional[str] = None
    req_type: Optional[str] = None
    priority: Optional[str] = None
    refined_prompt: Optional[str] = None
    selected_model: Optional[str] = None
    folder_id: Optional[str] = None


class AdminRefineIn(BaseModel):
    instruction: str = Field(..., min_length=1, max_length=10000)
    model: str = Field(default="", max_length=120)


class ApplyRefinementIn(BaseModel):
    refinement_id: Optional[str] = None


class ApproveRequestIn(BaseModel):
    title: Optional[str] = None
    refined_prompt: Optional[str] = None
    selected_model: Optional[str] = None
    folder_id: Optional[str] = None
    tags: Optional[List[str]] = None
    git_mode: str = Field(default="DIRECT", max_length=20)  # DIRECT | WORKTREE | BRANCH
    git_base_branch: str = Field(default="", max_length=120)
    git_branch: str = Field(default="", max_length=120)
    dirty_policy: str = Field(default="IGNORE_FROM_BASE", max_length=32)


class RejectRequestIn(BaseModel):
    reason: str = Field(..., min_length=1, max_length=2000)
    discard_git: bool = False


class CompleteRequestIn(BaseModel):
    note: str = Field(default="", max_length=2000)
    release_id: Optional[str] = Field(default=None, max_length=80)
    merge_git: bool = False
    merge_target_branch: str = Field(default="", max_length=120)
    merge_strategy: str = Field(default="SQUASH", max_length=20)
    merge_commit_message: str = Field(default="", max_length=400)
    cleanup_git: bool = True


class GitMergeRequestIn(BaseModel):
    target_branch: str = Field(default="", max_length=120)
    merge_strategy: str = Field(default="SQUASH", max_length=20)
    commit_message: str = Field(default="", max_length=400)
    cleanup: bool = True


class SettingsUpdateIn(BaseModel):
    scan_roots: Optional[List[str]] = None
    max_concurrent_plans: Optional[int] = Field(default=None, ge=1, le=32)
    plan_timeout_seconds: Optional[int] = Field(default=None, ge=30, le=3600)
    default_plan_model: Optional[str] = None
    default_exec_model: Optional[str] = None
    model_preset_light: Optional[str] = None
    model_preset_balanced: Optional[str] = None
    model_preset_heavy: Optional[str] = None
    auto_select_recommended_model: Optional[bool] = None
    agy_binary: Optional[str] = None


class CredentialsUpdateIn(BaseModel):
    ls_address: str = Field(..., min_length=3)
    csrf_token: str = Field(..., min_length=4)


class JiraSettingsUpdateIn(BaseModel):
    jira_base_url: Optional[str] = None
    jira_auth_type: Optional[str] = None
    jira_username: Optional[str] = None
    jira_password: Optional[str] = None
    jira_token: Optional[str] = None
    jira_cookie: Optional[str] = None
    jira_fetch_comments: Optional[bool] = None
    jira_fetch_attachments: Optional[bool] = None


class JiraTestIn(BaseModel):
    sample_issue_key: str = ""


class ExtensionImageIn(BaseModel):
    filename: str = "jira_image.png"
    mime_type: str = "image/png"
    data_base64: str


class JiraImportIn(BaseModel):
    project_id: str
    requester_name: str = Field(default="", max_length=60)
    folder_id: str = Field(default="", max_length=80)
    mode: str = Field(default="chat_plan")  # "chat_plan" | "direct_review"
    auto_dev_refine: bool = False
    jira_url: str = Field(default="", max_length=500)
    extra_note: str = Field(default="", max_length=4000)
    issue_data: Optional[Dict[str, Any]] = None
    uploaded_images: List[ExtensionImageIn] = Field(default_factory=list)


class UserLoginIn(BaseModel):
    username: str = Field(..., min_length=1, max_length=60)


class UserProjectAssignmentIn(BaseModel):
    project_id: str
    is_project_admin: bool = False


class AdminCreateUserIn(BaseModel):
    username: str = Field(..., min_length=1, max_length=40)
    display_name: str = Field(default="", max_length=40)
    role: str = Field(default="BUSINESS", max_length=20)
    remark: str = Field(default="", max_length=300)
    projects: List[UserProjectAssignmentIn] = Field(default_factory=list)


class AdminApproveUserIn(BaseModel):
    projects: Optional[List[UserProjectAssignmentIn]] = None


class AdminUpdateUserIn(BaseModel):
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=40)
    status: Optional[str] = None
    role: Optional[str] = None
    remark: Optional[str] = None


class AdminSetUserProjectsIn(BaseModel):
    projects: List[UserProjectAssignmentIn] = Field(default_factory=list)


class ProjectPromptsUpdateIn(BaseModel):
    plan_prompt: str = Field(default="", max_length=20000)
    refine_prompt: str = Field(default="", max_length=20000)
    exec_prompt: str = Field(default="", max_length=20000)
    release_prompt: str = Field(default="", max_length=20000)
    bound_skills: List[Dict[str, Any]] = Field(default_factory=list)
    default_plan_model: Optional[str] = None
    default_exec_model: Optional[str] = None


class ReleaseCreateIn(BaseModel):
    project_id: str
    version: str = Field(..., min_length=1, max_length=60)
    title: str = Field(default="", max_length=160)
    description: str = Field(default="", max_length=4000)
    status: str = Field(default="PLANNING", max_length=20)
    artifact_path: str = Field(default="", max_length=500)
    request_ids: List[int] = Field(default_factory=list)


class ReleaseUpdateIn(BaseModel):
    version: Optional[str] = Field(default=None, min_length=1, max_length=60)
    title: Optional[str] = Field(default=None, max_length=160)
    description: Optional[str] = Field(default=None, max_length=4000)
    status: Optional[str] = Field(default=None, max_length=20)
    artifact_path: Optional[str] = Field(default=None, max_length=500)
    pack_prompt: Optional[str] = Field(default=None, max_length=30000)
    request_ids: Optional[List[int]] = None


class ReleasePublishIn(BaseModel):
    create_git_tag: bool = True
    tag_name: str = Field(default="", max_length=80)
    tag_message: str = Field(default="", max_length=500)
    artifact_path: Optional[str] = Field(default=None, max_length=500)


class ReleaseDispatchPackIn(BaseModel):
    pack_prompt: Optional[str] = Field(default=None, max_length=30000)
    selected_model: Optional[str] = Field(default=None, max_length=120)


class ProjectSkillCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    description: str = Field(default="", max_length=400)
    content: str = Field(default="", max_length=30000)
    stages: str = Field(default="ALL")  # ALL | PLAN | EXEC
    enabled: bool = True


class ProjectSkillUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    description: Optional[str] = Field(default=None, max_length=400)
    content: Optional[str] = Field(default=None, max_length=30000)
    stages: Optional[str] = None
    enabled: Optional[bool] = None


class PasswordUpdateIn(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=4, max_length=128)


# ---------------- User Auth & Public APIs ----------------

@app.post("/api/auth/login")
async def api_user_login(body: UserLoginIn, response: Response):
    user = db.find_user_for_login(body.username)
    if not user:
        raise HTTPException(status_code=401, detail="用户名不存在，请联系管理员在后台添加该用户")
    status = user.get("status")
    if status != "ACTIVE":
        raise HTTPException(status_code=403, detail="该用户账号未启用或已停用，请联系管理员。")

    token = _create_user_token(user["id"])
    response.set_cookie(
        key=USER_COOKIE,
        value=token,
        max_age=TOKEN_TTL_SECONDS,
        httponly=True,
        samesite="lax",
    )
    projects = db.list_projects_for_user(user["id"])
    is_any_pa = any(p["is_project_admin"] for p in projects)
    user_role = db.normalize_user_role(user.get("role"))
    return {
        "ok": True,
        "token": token,
        "user": user,
        "projects": projects,
        "is_any_project_admin": is_any_pa,
        "can_switch_role": (user_role in ("DEV", "ARCHITECT")) or is_any_pa,
    }


@app.post("/api/auth/logout")
async def api_user_logout(response: Response):
    response.delete_cookie(USER_COOKIE)
    return {"ok": True}


@app.get("/api/auth/me")
async def api_user_me(request: Request):
    user = get_optional_user(request)
    if not user:
        return {
            "authenticated": False,
            "user": None,
            "projects": [],
            "is_any_project_admin": False,
            "can_switch_role": False,
        }
    projects = db.list_projects_for_user(user["id"])
    is_any_pa = any(p["is_project_admin"] for p in projects)
    user_role = db.normalize_user_role(user.get("role"))
    return {
        "authenticated": True,
        "user": user,
        "projects": projects,
        "is_any_project_admin": is_any_pa,
        "can_switch_role": (user_role in ("DEV", "ARCHITECT")) or is_any_pa,
    }


@app.get("/api/projects")
async def api_list_enabled_projects(user: Dict[str, Any] = Depends(require_user)):
    projects = db.list_projects_for_user(user["id"])
    return {"projects": projects}


@app.get("/api/folders")
async def api_list_folders(
    project_id: Optional[str] = Query(default=None),
    actor: Dict[str, Any] = Depends(require_user_or_admin),
):
    folders = db.list_folders(project_id=project_id)
    if not actor["is_system_admin"]:
        assigned = {p["project_id"] for p in db.list_projects_for_user(actor["user"]["id"])}
        folders = [f for f in folders if not f.get("project_id") or f["project_id"] in assigned]
    return {"folders": folders}


@app.post("/api/folders")
async def api_create_folder(body: FolderCreateIn, actor: Dict[str, Any] = Depends(require_user_or_admin)):
    created_by = "管理员" if actor["is_system_admin"] else actor["user"]["display_name"]
    if not actor["is_system_admin"] and body.project_id:
        _assert_project_assigned(actor["user"], body.project_id)
    folder = db.create_folder(
        name=body.name,
        project_id=body.project_id,
        description=body.description,
        created_by=body.created_by or created_by,
    )
    return {"folder": folder}


@app.get("/api/folders/{folder_id}")
async def api_get_folder_detail(folder_id: str, actor: Dict[str, Any] = Depends(require_user_or_admin)):
    folder = db.get_folder(folder_id)
    if not folder:
        raise HTTPException(status_code=404, detail="需求文件夹不存在")
    if actor["is_system_admin"]:
        sessions = db.list_sessions(folder_id=folder_id, limit=100)
        requests = db.list_change_requests(status="ALL", folder_id=folder_id, limit=150)
        logs = db.list_folder_change_logs(folder_id)
    else:
        user = actor["user"]
        if folder.get("project_id"):
            _assert_project_assigned(user, folder["project_id"])
        sessions = db.list_sessions_for_user(user, scope="managed_all", folder_id=folder_id, limit=100)
        visible_sids = {s["id"] for s in sessions}
        all_reqs = db.list_change_requests(status="ALL", folder_id=folder_id, limit=150)
        requests = [r for r in all_reqs if r["session_id"] in visible_sids]
        visible_rids = {r["id"] for r in requests}
        all_logs = db.list_folder_change_logs(folder_id)
        logs = [l for l in all_logs if not l.get("request_id") or l["request_id"] in visible_rids]
    return {
        "folder": folder,
        "sessions": sessions,
        "requests": requests,
        "change_logs": logs,
    }


@app.patch("/api/folders/{folder_id}")
async def api_update_folder(
    folder_id: str,
    body: FolderUpdateIn,
    actor: Dict[str, Any] = Depends(require_user_or_admin),
):
    if not db.get_folder(folder_id):
        raise HTTPException(status_code=404, detail="需求文件夹不存在")
    patch = body.model_dump(exclude_none=True)
    if not actor["is_system_admin"] and patch.get("project_id"):
        _assert_project_assigned(actor["user"], patch["project_id"])
    updated = db.update_folder(folder_id, **patch)
    return {"folder": updated}


@app.delete("/api/folders/{folder_id}")
async def api_delete_folder(folder_id: str, actor: Dict[str, Any] = Depends(require_user_or_admin)):
    ok = db.delete_folder(folder_id)
    if not ok:
        raise HTTPException(status_code=404, detail="需求文件夹不存在")
    return {"ok": True}


@app.post("/api/folders/{folder_id}/logs")
async def api_add_folder_log(
    folder_id: str,
    body: FolderChangeLogCreateIn,
    actor: Dict[str, Any] = Depends(require_user_or_admin),
):
    if not db.get_folder(folder_id):
        raise HTTPException(status_code=404, detail="需求文件夹不存在")
    default_author = "管理员" if actor["is_system_admin"] else actor["user"]["display_name"]
    log = db.add_folder_change_log(
        folder_id=folder_id,
        title=body.title,
        change_summary=body.change_summary,
        author=body.author or default_author,
        status=body.status,
        request_id=body.request_id,
    )
    return {"log": log}


@app.delete("/api/folders/{folder_id}/logs/{log_id}")
async def api_delete_folder_log(
    folder_id: str,
    log_id: str,
    _actor: Dict[str, Any] = Depends(require_user_or_admin),
):
    if not db.get_folder(folder_id):
        raise HTTPException(status_code=404, detail="需求文件夹不存在")
    ok = db.delete_folder_change_log(log_id)
    if not ok:
        raise HTTPException(status_code=404, detail="更改记录不存在")
    return {"ok": True}


@app.get("/api/sessions")
async def api_list_sessions(
    scope: str = Query(default="mine"),  # "mine" | "managed_all"
    project_id: Optional[str] = Query(default=None),
    folder_id: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(require_user),
):
    sessions = db.list_sessions_for_user(
        user=user,
        scope="managed_all" if scope == "managed_all" else "mine",
        project_id=project_id,
        folder_id=folder_id,
        limit=100,
    )
    return {"sessions": sessions}


@app.post("/api/sessions")
async def api_create_session(body: CreateSessionIn, user: Dict[str, Any] = Depends(require_user)):
    _assert_project_assigned(user, body.project_id)
    if body.folder_id and not db.get_folder(body.folder_id):
        raise HTTPException(status_code=404, detail="所选需求文件夹不存在")
    session = db.create_session(
        project_id=body.project_id,
        requester_name=user["display_name"],
        title=body.title,
        folder_id=body.folder_id,
        user_id=user["id"],
    )
    return {"session": session}


@app.patch("/api/sessions/{session_id}")
async def api_update_session(
    session_id: str,
    body: UpdateSessionIn,
    user: Dict[str, Any] = Depends(require_user),
):
    session = db.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    acc = _assert_session_access(user, session, write=True)
    patch = body.model_dump(exclude_none=True)
    if "title" in patch:
        patch["title"] = patch["title"].strip()
    if "folder_id" in patch and patch["folder_id"]:
        if not db.get_folder(patch["folder_id"]):
            raise HTTPException(status_code=404, detail="目标需求文件夹不存在")
    if "response_role" in patch:
        can_sw = db.normalize_user_role(user.get("role")) in ("DEV", "ARCHITECT") or bool(acc["is_project_admin"])
        if can_sw:
            rr = str(patch["response_role"]).strip().upper()
            patch["response_role"] = rr if rr in db.VALID_USER_ROLES else ""
        else:
            patch.pop("response_role", None)
    updated = db.update_session(session_id, **patch)
    return {"session": updated}


@app.delete("/api/sessions/{session_id}")
async def api_delete_session(session_id: str, user: Dict[str, Any] = Depends(require_user)):
    session = db.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    _assert_session_access(user, session, write=True)
    if plan_queue.is_session_busy(session_id):
        raise HTTPException(status_code=409, detail="该会话正在生成方案，请等完成后再删除")
    ok = db.delete_session(session_id)
    if ok:
        upload_dir = UPLOADS_DIR / session_id
        if upload_dir.exists():
            shutil.rmtree(upload_dir, ignore_errors=True)
    return {"ok": ok}


@app.get("/api/sessions/{session_id}")
async def api_get_session(session_id: str, user: Dict[str, Any] = Depends(require_user)):
    session = db.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    access = _assert_session_access(user, session, write=False)
    messages = db.list_messages(session_id)
    active_task = plan_queue.get_task_info(session.get("active_task_id") or "")
    # If DB still points to a finished/nonexistent task (e.g. after server restart), clear it
    if session.get("active_task_id") and not active_task:
        db.update_session(session_id, active_task_id="")
        session["active_task_id"] = ""

    # Latest change request & recent request history for this session
    with db.get_conn() as conn:
        req_row = conn.execute(
            "SELECT * FROM change_requests WHERE session_id = ? ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    latest_req = None
    if req_row:
        latest_req = {
            "id": req_row["id"],
            "title": req_row["title"],
            "status": req_row["status"],
            "req_type": req_row["req_type"],
            "priority": req_row["priority"],
            "estimated_scope": req_row["estimated_scope"] or "MEDIUM",
            "requester_note": req_row["requester_note"] or "",
            "folder_id": req_row["folder_id"] or "",
            "parent_request_id": req_row["parent_request_id"],
            "reject_reason": req_row["reject_reason"],
            "agy_run_state": req_row["agy_run_state"],
            "agy_summary": req_row["agy_summary"],
            "updated_at": req_row["updated_at"],
        }
    session_requests = db.list_session_requests(session_id, limit=20)

    return {
        "session": {
            "id": session["id"],
            "project_id": session["project_id"],
            "project_name": session["project_name"],
            "folder_id": session.get("folder_id") or "",
            "folder_name": session.get("folder_name") or "",
            "jira_key": session.get("jira_key") or "",
            "jira_url": session.get("jira_url") or "",
            "jira_type": session.get("jira_type") or "",
            "jira_priority": session.get("jira_priority") or "",
            "requester_name": session["requester_name"],
            "title": session["title"],
            "status": session["status"],
            "response_role": session.get("response_role") or "",
            "effective_role": (session.get("response_role") or session.get("user_role") or "BUSINESS").upper(),
            "has_plan": bool((session.get("latest_plan") or "").strip()),
            "created_at": session["created_at"],
            "updated_at": session["updated_at"],
        },
        "access": access,
        "messages": messages,
        "active_task": active_task,
        "latest_request": latest_req,
        "session_requests": session_requests,
        "queue": plan_queue.get_summary(),
    }


@app.post("/api/sessions/{session_id}/attachments")
async def api_upload_attachments(
    session_id: str,
    files: List[UploadFile] = File(...),
    user: Dict[str, Any] = Depends(require_user),
):
    session = db.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    _assert_session_access(user, session, write=True)

    session_dir = UPLOADS_DIR / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    uploaded: List[Dict[str, Any]] = []

    for f in files:
        orig_name = Path(f.filename or "screenshot.png").name
        ext = Path(orig_name).suffix.lower()
        if not ext:
            guessed = mimetypes.guess_extension(f.content_type or "image/png") or ".png"
            ext = ".jpg" if guessed == ".jpe" else guessed
        if ext not in ALLOWED_IMAGE_EXTS:
            raise HTTPException(status_code=400, detail=f"仅支持常见图片格式（PNG/JPG/WEBP/GIF），收到：{orig_name}")

        data = await f.read()
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=400, detail=f"图片 {orig_name} 超过 15MB 限制")
        if not data:
            continue

        safe_name = f"{uuid.uuid4().hex[:12]}{ext}"
        dest = (session_dir / safe_name).resolve()
        dest.write_bytes(data)

        att = db.create_attachment(
            session_id=session_id,
            filename=orig_name,
            stored_path=str(dest),
            mime_type=f.content_type or mimetypes.guess_type(orig_name)[0] or "image/png",
            size_bytes=len(data),
        )
        uploaded.append(
            {
                "id": att["id"],
                "filename": att["filename"],
                "mime_type": att["mime_type"],
                "size_bytes": att["size_bytes"],
                "url": f"/api/attachments/{att['id']}",
            }
        )

    return {"attachments": uploaded}


@app.get("/api/attachments/{attachment_id}")
async def api_get_attachment(attachment_id: str, actor: Dict[str, Any] = Depends(require_user_or_admin)):
    att = db.get_attachment(attachment_id)
    if not att:
        raise HTTPException(status_code=404, detail="附件不存在")
    if not actor["is_system_admin"]:
        session = db.get_session(att["session_id"])
        if not session:
            raise HTTPException(status_code=404, detail="关联会话不存在")
        _assert_session_access(actor["user"], session, write=False)
    path = Path(att["stored_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="附件文件已丢失")
    return FileResponse(path, media_type=att["mime_type"], filename=att["filename"])


@app.post("/api/sessions/{session_id}/messages")
async def api_send_message(
    session_id: str,
    body: SendMessageIn,
    user: Dict[str, Any] = Depends(require_user),
):
    session = db.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    acc = _assert_session_access(user, session, write=True)
    if body.response_role is not None:
        can_sw = db.normalize_user_role(user.get("role")) in ("DEV", "ARCHITECT") or bool(acc["is_project_admin"])
        if can_sw:
            rr = body.response_role.strip().upper()
            db.update_session(session_id, response_role=(rr if rr in db.VALID_USER_ROLES else ""))

    raw_atts = db.get_attachments_by_ids(body.attachment_ids)
    # Only allow attachments belonging to this session
    atts = [
        {
            "id": a["id"],
            "filename": a["filename"],
            "stored_path": a["stored_path"],
            "mime_type": a["mime_type"],
            "url": f"/api/attachments/{a['id']}",
        }
        for a in raw_atts
        if a["session_id"] == session_id
    ]

    if plan_queue.is_session_busy(session_id):
        raise HTTPException(status_code=409, detail="当前对话正在分析中，请等待本轮方案返回后再发送新消息。")

    final_content = body.content.strip()
    jira_refs = extract_jira_refs(final_content)
    pulled_issues: List[Dict[str, Any]] = []
    jira_errors: List[str] = []

    if jira_refs:
        for ref in jira_refs[:3]:
            try:
                issue = await fetch_jira_issue(ref["key"], base_url=ref["base_url"])
                pulled_issues.append(issue)
                if issue.get("image_attachments"):
                    downloaded = await download_jira_images_to_session(session_id, issue["image_attachments"])
                    atts.extend(downloaded)
            except JiraError as exc:
                jira_errors.append(f"{ref['key']}：{exc}")

    if pulled_issues:
        first_issue = pulled_issues[0]
        # Strip raw URL from extra note if user also typed extra instructions
        extra_note = final_content
        for ref in jira_refs:
            extra_note = extra_note.replace(ref["url"], "").strip()
        blocks = [format_jira_issue_context(iss, extra_note if idx == 0 else "") for idx, iss in enumerate(pulled_issues)]
        final_content = "\n\n---\n\n".join(blocks)

        session_patch: Dict[str, Any] = {
            "jira_key": first_issue["key"],
            "jira_url": first_issue["url"],
            "jira_type": first_issue["issue_type"],
            "jira_priority": first_issue["mapped_priority"],
        }
        if session["title"] == "新需求讨论" or session["title"].startswith("http"):
            session_patch["title"] = f"[{first_issue['key']}] {first_issue['summary'][:56]}"
        db.update_session(session_id, **session_patch)
    elif session["title"] == "新需求讨论":
        first_line = final_content.splitlines()[0][:36]
        if first_line:
            db.update_session(session_id, title=first_line)

    msg = db.add_message(
        session_id=session_id,
        role="user",
        content=final_content,
        attachments=atts,
        meta={"jira_keys": [i["key"] for i in pulled_issues]} if pulled_issues else {},
    )

    if jira_errors:
        db.add_message(
            session_id=session_id,
            role="system",
            content="检测到 Jira 链接，但自动拉取未成功：\n- " + "\n- ".join(jira_errors) + "\n\n可让管理员在「管理后台 → 系统设置 → Jira 集成」配置访问凭证，或安装浏览器插件从 Jira 页面免密一键发送。",
            meta={"is_error": True, "event": "jira_fetch_error"},
        )
        # If the user only pasted Jira URL(s) and none could be fetched, don't waste an AI call on bare URLs
        stripped_text = body.content.strip()
        for ref in jira_refs:
            stripped_text = stripped_text.replace(ref["url"], "").strip()
        if not pulled_issues and not stripped_text and not atts:
            return {"message": msg, "task": None, "jira_errors": jira_errors}

    try:
        task = await plan_queue.enqueue(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    return {
        "message": msg,
        "task": plan_queue.get_task_info(task.id),
        "jira_issues": [{"key": i["key"], "issue_type": i["issue_type"], "mapped_req_type": i["mapped_req_type"]} for i in pulled_issues],
    }


@app.post("/api/sessions/{session_id}/retry")
async def api_retry_last_plan(
    session_id: str,
    body: Optional[RetryPlanIn] = None,
    user: Dict[str, Any] = Depends(require_user),
):
    session = db.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    acc = _assert_session_access(user, session, write=True)
    if body and body.response_role is not None:
        can_sw = db.normalize_user_role(user.get("role")) in ("DEV", "ARCHITECT") or bool(acc["is_project_admin"])
        if can_sw:
            rr = body.response_role.strip().upper()
            db.update_session(session_id, response_role=(rr if rr in db.VALID_USER_ROLES else ""))
    if plan_queue.is_session_busy(session_id):
        raise HTTPException(status_code=409, detail="当前对话正在分析中，请稍候。")
    msgs = db.list_messages(session_id)
    if not any(m["role"] == "user" for m in msgs):
        raise HTTPException(status_code=400, detail="当前会话还没有需求消息，无法重新生成。")

    db.remove_trailing_replies(session_id)
    try:
        task = await plan_queue.enqueue(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"task": plan_queue.get_task_info(task.id)}


@app.post("/api/sessions/{session_id}/submit")
async def api_submit_change_request(
    session_id: str,
    body: SubmitRequestIn,
    user: Dict[str, Any] = Depends(require_user),
):
    session = db.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    _assert_session_access(user, session, write=True)

    active_task = plan_queue.get_task_info(session.get("active_task_id") or "")
    if active_task and active_task["status"] in ("QUEUED", "RUNNING"):
        raise HTTPException(status_code=409, detail="当前方案还在生成中，请等生成完成后再提交审核。")

    plan_snapshot = (session.get("latest_plan") or "").strip()
    if not plan_snapshot:
        raise HTTPException(status_code=400, detail="请先与助手沟通并生成实施方案后，再提交修改请求。")

    messages = db.list_messages(session_id)
    all_atts = db.list_session_attachments(session_id)
    att_list = [
        {
            "id": a["id"],
            "filename": a["filename"],
            "stored_path": a["stored_path"],
            "mime_type": a["mime_type"],
            "url": f"/api/attachments/{a['id']}",
        }
        for a in all_atts
    ]

    eff_title = body.title.strip()
    eff_req_type = body.req_type.strip() or "功能修改"
    eff_priority = body.priority.strip() or "中"
    eff_note = body.requester_note.strip()
    eff_folder_id = (
        body.folder_id if body.folder_id is not None else (session.get("folder_id") or "")
    ).strip()
    if eff_folder_id and not db.get_folder(eff_folder_id):
        raise HTTPException(status_code=404, detail="所选需求文件夹不存在")
    eff_scope = (body.estimated_scope or "MEDIUM").strip().upper()
    if eff_scope not in ("SMALL", "MEDIUM", "LARGE"):
        eff_scope = "MEDIUM"

    session_reqs = db.list_session_requests(session_id, limit=1)
    latest_req = db.get_change_request(session_reqs[0]["id"]) if session_reqs else None

    mode = (body.submit_mode or "AUTO").strip().upper()
    if mode not in ("AUTO", "UPDATE_PENDING", "CREATE_NEW"):
        mode = "AUTO"
    if mode == "AUTO":
        mode = "UPDATE_PENDING" if (latest_req and latest_req["status"] == "PENDING_REVIEW") else "CREATE_NEW"

    if mode == "UPDATE_PENDING":
        tid = body.target_request_id or (latest_req["id"] if latest_req else None)
        target_req = db.get_change_request(tid) if tid else None
        if not target_req or target_req["session_id"] != session_id:
            raise HTTPException(status_code=404, detail="未找到可更新的待审核请求单")
        if target_req["status"] != "PENDING_REVIEW":
            raise HTTPException(
                status_code=409,
                detail=f"请求 #{target_req['id']} 状态已变更为 {target_req['status']}，无法直接更新原单，请刷新后以新请求提交。",
            )
        if plan_queue.is_request_refining(target_req["id"]):
            raise HTTPException(
                status_code=409,
                detail=f"管理员正在对请求 #{target_req['id']} 进行 AI 技术方案深化，请稍候完成后再更新。",
            )

        parent_req = (
            db.get_change_request(target_req["parent_request_id"])
            if target_req.get("parent_request_id")
            else None
        )
        refined_prompt = build_default_refined_prompt(
            project_name=session["project_name"],
            project_path=session["project_path"],
            requester_name=session["requester_name"],
            title=eff_title,
            req_type=eff_req_type,
            priority=eff_priority,
            requester_note=eff_note,
            messages=messages,
            plan_snapshot=plan_snapshot,
            attachments=att_list,
            jira_key=session.get("jira_key") or "",
            jira_url=session.get("jira_url") or "",
            jira_type=session.get("jira_type") or "",
            project_id=session["project_id"],
            parent_request=parent_req,
        )
        updated_req = db.update_change_request(
            target_req["id"],
            title=eff_title,
            req_type=eff_req_type,
            priority=eff_priority,
            estimated_scope=eff_scope,
            requester_note=eff_note,
            plan_snapshot=plan_snapshot,
            attachments=att_list,
            refined_prompt=refined_prompt,
            folder_id=eff_folder_id,
        )
        db.update_session(session_id, title=eff_title, folder_id=eff_folder_id)
        db.link_session_tokens_to_request(session_id, target_req["id"], eff_folder_id)

        if db.list_admin_refinements(target_req["id"]):
            db.add_admin_refinement(
                request_id=target_req["id"],
                role="system",
                content="提报人在待审核期间更新了需求方案与补充说明，系统已同步刷新下方「需求修饰器」草稿，请重新核对或继续技术方案深化。",
                meta={"event": "resubmitted"},
            )

        if eff_folder_id:
            db.add_folder_change_log(
                folder_id=eff_folder_id,
                request_id=target_req["id"],
                title=f"更新待审请求 #{target_req['id']}：{eff_title}",
                change_summary=eff_note or f"由 {session['requester_name']} 更新方案后重新提交审核（{eff_req_type}，优先级：{eff_priority}）。",
                author=session["requester_name"],
                status="PENDING_REVIEW",
            )

        db.add_message(
            session_id=session_id,
            role="system",
            content=f"已更新待审核请求 **#{target_req['id']}（{eff_title}）** 的最新方案与内容，继续等待管理员审核。",
            meta={"request_id": target_req["id"], "event": "resubmitted"},
        )
        return {"request": updated_req, "action": "updated"}

    parent_req = latest_req
    refined_prompt = build_default_refined_prompt(
        project_name=session["project_name"],
        project_path=session["project_path"],
        requester_name=session["requester_name"],
        title=eff_title,
        req_type=eff_req_type,
        priority=eff_priority,
        requester_note=eff_note,
        messages=messages,
        plan_snapshot=plan_snapshot,
        attachments=att_list,
        jira_key=session.get("jira_key") or "",
        jira_url=session.get("jira_url") or "",
        jira_type=session.get("jira_type") or "",
        project_id=session["project_id"],
        parent_request=parent_req,
    )

    proj_obj = db.get_project(session["project_id"])
    rec = recommend_exec_model(
        title=eff_title,
        req_type=eff_req_type,
        plan_snapshot=plan_snapshot,
        estimated_scope=eff_scope,
        project=proj_obj,
    )
    if config.get("auto_select_recommended_model", True):
        init_exec_model = rec["recommended_model"]
    else:
        init_exec_model = ((proj_obj or {}).get("default_exec_model") or "").strip() or config.get("default_exec_model", "pro")

    req = db.create_change_request(
        session_id=session_id,
        project_id=session["project_id"],
        requester_name=session["requester_name"],
        title=eff_title,
        req_type=eff_req_type,
        priority=eff_priority,
        requester_note=eff_note,
        plan_snapshot=plan_snapshot,
        attachments=att_list,
        refined_prompt=refined_prompt,
        default_model=init_exec_model,
        folder_id=eff_folder_id,
        jira_key=session.get("jira_key") or "",
        jira_url=session.get("jira_url") or "",
        jira_type=session.get("jira_type") or "",
        user_id=user["id"],
        estimated_scope=eff_scope,
        parent_request_id=(parent_req["id"] if parent_req else None),
    )
    db.link_session_tokens_to_request(session_id, req["id"], eff_folder_id)

    parent_desc = f"（基于前序请求 #{parent_req['id']} 延续提交）" if parent_req else ""
    if eff_folder_id:
        db.add_folder_change_log(
            folder_id=eff_folder_id,
            request_id=req["id"],
            title=f"提交修改请求 #{req['id']}：{req['title']}",
            change_summary=eff_note or f"由 {session['requester_name']} 提交 {req['req_type']}（优先级：{req['priority']}）{parent_desc}，等待管理员审核。",
            author=session["requester_name"],
            status="PENDING_REVIEW",
        )

    db.add_message(
        session_id=session_id,
        role="system",
        content=f"已提交修改请求 **#{req['id']}（{req['title']}）**{parent_desc}，等待管理员审核并派发执行。",
        meta={"request_id": req["id"], "event": "submitted", "parent_request_id": parent_req["id"] if parent_req else None},
    )

    return {"request": req, "action": "created"}


@app.post("/api/sessions/{session_id}/requests/{req_id}/withdraw")
async def api_withdraw_change_request(
    session_id: str,
    req_id: int,
    user: Dict[str, Any] = Depends(require_user),
):
    session = db.get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    _assert_session_access(user, session, write=True)

    req = db.get_change_request(req_id)
    if not req or req["session_id"] != session_id:
        raise HTTPException(status_code=404, detail="修改请求不存在")
    if req["status"] != "PENDING_REVIEW":
        raise HTTPException(status_code=409, detail="仅「待管理员审核」状态的请求单支持撤回")
    if plan_queue.is_request_refining(req_id):
        raise HTTPException(status_code=409, detail="管理员正在对该请求进行 AI 技术方案深化，请稍后再试")

    updated = db.update_change_request(req_id, status="REJECTED", reject_reason="提报人主动撤回修改")
    db.add_message(
        session_id=session_id,
        role="system",
        content=f"提报人已撤回待审核请求 **#{req_id}（{req['title']}）**，可在下方继续修改方案后重新提交。",
        meta={"request_id": req_id, "event": "withdrawn"},
    )
    if req.get("folder_id"):
        db.add_folder_change_log(
            folder_id=req["folder_id"],
            request_id=req_id,
            title=f"撤回待审请求 #{req_id}：{req['title']}",
            change_summary="提报人主动撤回修改，等待完善方案后重新提交。",
            author=session["requester_name"],
            status="REJECTED",
        )
    return {"request": updated}


def _normalize_extension_issue(raw: Dict[str, Any], fallback_url: str = "") -> Dict[str, Any]:
    key = (raw.get("key") or "").strip().upper()
    url = (raw.get("url") or fallback_url or "").strip()
    issue_type = (raw.get("issue_type") or raw.get("issuetype") or "").strip()
    priority = (raw.get("priority") or "").strip()
    type_info = classify_jira_issue_type(issue_type)
    comments = []
    for cm in (raw.get("comments") or [])[-12:]:
        body = clean_jira_wiki(cm.get("body") or "")
        if body:
            comments.append(
                {
                    "author": (cm.get("author") or "").strip(),
                    "created": (cm.get("created") or "")[:16].replace("T", " "),
                    "body": body,
                }
            )
    return {
        "key": key or "JIRA",
        "url": url,
        "base_url": "",
        "summary": (raw.get("summary") or key or "Jira 需求").strip(),
        "description": clean_jira_wiki(raw.get("description") or ""),
        "issue_type": issue_type,
        "type_category": type_info["category"],
        "mapped_req_type": type_info["req_type"],
        "type_label": type_info["label"],
        "priority": priority,
        "mapped_priority": map_jira_priority(priority),
        "status": (raw.get("status") or "").strip(),
        "reporter": (raw.get("reporter") or "").strip(),
        "assignee": (raw.get("assignee") or "").strip(),
        "labels": raw.get("labels") or [],
        "components": raw.get("components") or [],
        "comments": comments,
        "image_attachments": [],
    }


@app.post("/api/jira/import")
async def api_jira_import(body: JiraImportIn, user: Dict[str, Any] = Depends(require_user)):
    """Import a Jira issue (via server REST API or pre-fetched by browser extension) into chat or directly into Admin Review."""
    _assert_project_assigned(user, body.project_id)
    project = db.get_project(body.project_id)
    if not project or not project["enabled"]:
        raise HTTPException(status_code=404, detail="所选项目不存在或未开放")
    if body.folder_id and not db.get_folder(body.folder_id):
        raise HTTPException(status_code=404, detail="所选需求文件夹不存在")

    requester_name = user["display_name"]
    issue: Optional[Dict[str, Any]] = None
    from_extension = bool(body.issue_data)

    if from_extension:
        issue = _normalize_extension_issue(body.issue_data or {}, fallback_url=body.jira_url)
    else:
        refs = extract_jira_refs(body.jira_url)
        if not refs:
            bare = body.jira_url.strip().upper()
            if "-" in bare and " " not in bare and not bare.startswith("HTTP"):
                jc = config.get_jira_config()
                if not jc["base_url"]:
                    raise HTTPException(status_code=400, detail="请填写完整的 Jira 链接，或在后台配置默认 Jira 地址")
                refs = [{"base_url": jc["base_url"], "key": bare, "url": f"{jc['base_url']}/browse/{bare}"}]
            else:
                raise HTTPException(status_code=400, detail="未能识别有效的 Jira 链接或单号（示例：https://jira.example.com/browse/PROJ-123）")
        try:
            issue = await fetch_jira_issue(refs[0]["key"], base_url=refs[0]["base_url"])
        except JiraError as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    title = f"[{issue['key']}] {issue['summary'][:64]}"
    session = db.create_session(
        project_id=body.project_id,
        requester_name=requester_name,
        title=title,
        folder_id=body.folder_id,
        user_id=user["id"],
    )
    db.update_session(
        session["id"],
        jira_key=issue["key"],
        jira_url=issue["url"],
        jira_type=issue["issue_type"],
        jira_priority=issue["mapped_priority"],
    )

    saved_atts: List[Dict[str, Any]] = []
    if from_extension and body.uploaded_images:
        session_dir = UPLOADS_DIR / session["id"]
        session_dir.mkdir(parents=True, exist_ok=True)
        for img in body.uploaded_images[:8]:
            try:
                raw_b64 = img.data_base64.split(",", 1)[-1]
                raw_bytes = base64.b64decode(raw_b64)
                if not raw_bytes or len(raw_bytes) > MAX_UPLOAD_BYTES:
                    continue
                orig_name = Path(img.filename or "jira_img.png").name
                ext = Path(orig_name).suffix.lower()
                if ext not in ALLOWED_IMAGE_EXTS:
                    ext = ".png"
                dest = (session_dir / f"jira_{uuid.uuid4().hex[:10]}{ext}").resolve()
                dest.write_bytes(raw_bytes)
                rec = db.create_attachment(
                    session_id=session["id"],
                    filename=orig_name,
                    stored_path=str(dest),
                    mime_type=img.mime_type or "image/png",
                    size_bytes=len(raw_bytes),
                )
                saved_atts.append(
                    {
                        "id": rec["id"],
                        "filename": rec["filename"],
                        "stored_path": rec["stored_path"],
                        "mime_type": rec["mime_type"],
                        "url": f"/api/attachments/{rec['id']}",
                    }
                )
            except Exception:
                continue
    elif not from_extension and issue.get("image_attachments"):
        saved_atts = await download_jira_images_to_session(session["id"], issue["image_attachments"])

    context_md = format_jira_issue_context(issue, user_extra_note=body.extra_note)
    db.add_message(
        session_id=session["id"],
        role="user",
        content=context_md,
        attachments=saved_atts,
        meta={"jira_keys": [issue["key"]], "source": "browser_extension" if from_extension else "jira_api"},
    )

    # Mode 1: Direct to Admin Review Console (already discussed in Jira -> hand off straight to dev!)
    if body.mode == "direct_review":
        type_info = classify_jira_issue_type(issue["issue_type"])
        plan_snapshot = f"（该需求已在 Jira 中完成业务沟通，经由 Jira 单 `{issue['key']}` 直通研发审核台）\n\n{context_md}"
        db.update_session(session["id"], latest_plan=plan_snapshot)
        messages = db.list_messages(session["id"])
        refined_prompt = build_default_refined_prompt(
            project_name=project["name"],
            project_path=project["local_path"],
            requester_name=requester_name,
            title=title,
            req_type=issue["mapped_req_type"],
            priority=issue["mapped_priority"],
            requester_note=body.extra_note.strip(),
            messages=messages,
            plan_snapshot=f"{type_info['dev_guidance']}\n\n{context_md}",
            attachments=saved_atts,
            jira_key=issue["key"],
            jira_url=issue["url"],
            jira_type=issue["issue_type"],
            project_id=project["id"],
        )
        req = db.create_change_request(
            session_id=session["id"],
            project_id=project["id"],
            requester_name=requester_name,
            title=title,
            req_type=issue["mapped_req_type"],
            priority=issue["mapped_priority"],
            requester_note=body.extra_note.strip(),
            plan_snapshot=plan_snapshot,
            attachments=saved_atts,
            refined_prompt=refined_prompt,
            default_model=config.get("default_exec_model", "pro"),
            folder_id=body.folder_id,
            jira_key=issue["key"],
            jira_url=issue["url"],
            jira_type=issue["issue_type"],
            user_id=user["id"],
        )
        if body.folder_id:
            db.add_folder_change_log(
                folder_id=body.folder_id,
                request_id=req["id"],
                title=f"从 Jira 直通审核 #{req['id']}：{title}",
                change_summary=f"来源 Jira：{issue['url']}（Type：{issue['issue_type']} → {issue['mapped_req_type']}，附件 {len(saved_atts)} 张）",
                author=requester_name,
                status="PENDING_REVIEW",
            )
        db.add_message(
            session_id=session["id"],
            role="system",
            content=f"已从 Jira **{issue['key']}** 直通提交修改请求 **#{req['id']}** 至管理员审核台（自动识别类型：**{issue['mapped_req_type']}**）。",
            meta={"request_id": req["id"], "event": "jira_direct_review"},
        )

        refine_task_info = None
        if body.auto_dev_refine:
            db.add_admin_refinement(
                request_id=req["id"],
                role="admin",
                content=f"自动分析 Jira {issue['key']}（Type: {issue['issue_type']}）：请结合真实项目源码与附带截图，给出面向开发的详细技术实施方案、涉及文件/类方法、边界风险与验证清单。",
                meta={"auto": True},
            )
            try:
                rtask = await plan_queue.enqueue_refinement(req["id"])
                refine_task_info = plan_queue.get_task_info(rtask.id)
            except ValueError:
                pass

        return {
            "mode": "direct_review",
            "session": db.get_session(session["id"]),
            "request": req,
            "jira": {
                "key": issue["key"],
                "issue_type": issue["issue_type"],
                "mapped_req_type": issue["mapped_req_type"],
                "images_saved": len(saved_atts),
            },
            "refine_task": refine_task_info,
        }

    # Mode 2: Chat & generate Type-aware business plan first
    task = await plan_queue.enqueue(session["id"])
    return {
        "mode": "chat_plan",
        "session": db.get_session(session["id"]),
        "task": plan_queue.get_task_info(task.id),
        "jira": {
            "key": issue["key"],
            "issue_type": issue["issue_type"],
            "mapped_req_type": issue["mapped_req_type"],
            "images_saved": len(saved_atts),
        },
    }


@app.get("/api/extension/download")
async def api_download_extension():
    """Package chrome-extension/ as a ready-to-unzip Chrome/Edge plugin ZIP."""
    ext_dir = BASE_DIR / "chrome-extension"
    if not ext_dir.exists():
        raise HTTPException(status_code=404, detail="浏览器插件目录不存在")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(ext_dir.rglob("*")):
            if file_path.is_file():
                zf.write(file_path, arcname=f"agy-jira-extension/{file_path.relative_to(ext_dir).as_posix()}")
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="agy-jira-extension.zip"'},
    )


# ---------------- Admin Auth APIs ----------------

@app.post("/api/admin/login")
async def api_admin_login(body: AdminLoginIn, response: Response):
    if not config.verify_admin_password(body.password):
        raise HTTPException(status_code=401, detail="管理员密码错误")
    token = _create_admin_token()
    response.set_cookie(
        key=ADMIN_COOKIE,
        value=token,
        max_age=TOKEN_TTL_SECONDS,
        httponly=True,
        samesite="lax",
    )
    return {
        "ok": True,
        "default_password_unchanged": config.get("admin_default_password_unchanged", False),
    }


@app.post("/api/admin/logout")
async def api_admin_logout(response: Response):
    response.delete_cookie(ADMIN_COOKIE)
    return {"ok": True}


@app.get("/api/admin/me")
async def api_admin_me(request: Request):
    authed = _verify_admin_token(_extract_admin_token(request))
    return {
        "authenticated": authed,
        "default_password_unchanged": config.get("admin_default_password_unchanged", False) if authed else False,
    }


# ---------------- Admin Dashboard & Review APIs ----------------

@app.get("/api/admin/overview", dependencies=[Depends(require_admin)])
async def api_admin_overview(project_id: Optional[str] = Query(default=None)):
    conn_status = await agy_client.check_connection()
    port = config.get("port", 8765)
    lan_urls = [f"http://{ip}:{port}" for ip in get_lan_ips()]
    pid = (project_id or "").strip() or None
    global_counts = db.get_request_counts()
    counts = db.get_request_counts(project_id=pid) if pid else global_counts
    return {
        "counts": counts,
        "global_counts": global_counts,
        "project_counts": db.get_project_request_counts_map(),
        "user_counts": db.get_user_counts(),
        "queue": plan_queue.get_summary(),
        "antigravity": conn_status,
        "lan_urls": lan_urls,
        "port": port,
    }


# ---------------- Admin User & Permission Management APIs ----------------

@app.get("/api/admin/users", dependencies=[Depends(require_admin)])
async def api_admin_list_users(status: str = Query(default="ALL")):
    return {
        "users": db.list_users(status=status),
        "counts": db.get_user_counts(),
    }


@app.post("/api/admin/users", dependencies=[Depends(require_admin)])
async def api_admin_create_user(body: AdminCreateUserIn):
    uname = body.username.strip()
    if not uname:
        raise HTTPException(status_code=400, detail="请输入用户名")
    if db.get_user_by_username(uname):
        raise HTTPException(status_code=409, detail="该用户名已存在")
    dname = body.display_name.strip() or uname
    user = db.create_user(
        username=uname,
        display_name=dname,
        password="",
        status="ACTIVE",
        remark=body.remark.strip(),
        role=body.role,
    )
    if body.projects:
        db.set_user_project_permissions(user["id"], [p.model_dump() for p in body.projects])
    user["projects"] = db.get_user_project_permissions(user["id"])
    return {"user": user}


@app.post("/api/admin/users/{user_id}/approve", dependencies=[Depends(require_admin)])
async def api_admin_approve_user(user_id: str, body: AdminApproveUserIn):
    if not db.get_user(user_id):
        raise HTTPException(status_code=404, detail="用户不存在")
    updated = db.update_user(user_id, status="ACTIVE", reject_reason="")
    if body.projects is not None:
        db.set_user_project_permissions(user_id, [p.model_dump() for p in body.projects])
    assert updated is not None
    updated["projects"] = db.get_user_project_permissions(user_id)
    return {"user": updated}


@app.patch("/api/admin/users/{user_id}", dependencies=[Depends(require_admin)])
async def api_admin_update_user(user_id: str, body: AdminUpdateUserIn):
    if not db.get_user(user_id):
        raise HTTPException(status_code=404, detail="用户不存在")
    patch = body.model_dump(exclude_none=True)
    if "status" in patch and patch["status"] not in ("ACTIVE", "DISABLED"):
        raise HTTPException(status_code=400, detail="无效的用户状态")
    updated = db.update_user(user_id, **patch)
    return {"user": updated}


@app.put("/api/admin/users/{user_id}/projects", dependencies=[Depends(require_admin)])
async def api_admin_set_user_projects(user_id: str, body: AdminSetUserProjectsIn):
    if not db.get_user(user_id):
        raise HTTPException(status_code=404, detail="用户不存在")
    perms = db.set_user_project_permissions(user_id, [p.model_dump() for p in body.projects])
    return {"projects": perms}


@app.delete("/api/admin/users/{user_id}", dependencies=[Depends(require_admin)])
async def api_admin_delete_user(user_id: str):
    ok = db.delete_user(user_id)
    if not ok:
        raise HTTPException(status_code=404, detail="用户不存在")
    return {"ok": True}


@app.get("/api/admin/requests", dependencies=[Depends(require_admin)])
async def api_admin_list_requests(
    status: str = Query(default="ALL"),
    folder_id: Optional[str] = Query(default=None),
    project_id: Optional[str] = Query(default=None),
):
    pid = (project_id or "").strip() or None
    reqs = db.list_change_requests(status=status, folder_id=folder_id, project_id=pid, limit=150)
    return {"requests": reqs, "counts": db.get_request_counts(project_id=pid)}


@app.get("/api/admin/requests/{req_id}", dependencies=[Depends(require_admin)])
async def api_admin_get_request(req_id: int):
    req = db.get_change_request(req_id)
    if not req:
        raise HTTPException(status_code=404, detail="需求单不存在")
    if req.get("agy_conversation_id"):
        try:
            _sync_desktop_tokens_for_request(req)
        except Exception:
            pass
    messages = db.list_messages(req["session_id"])
    refinements = db.list_admin_refinements(req_id)
    active_refine_task = plan_queue.get_task_info(req.get("active_refine_task_id") or "")
    if req.get("active_refine_task_id") and not active_refine_task:
        db.update_change_request(req_id, active_refine_task_id="")
        req["active_refine_task_id"] = ""
    token_summary = db.get_request_token_summary(req_id, req.get("session_id") or "")
    proj_obj = db.get_project(req["project_id"])
    model_rec = recommend_exec_model(
        title=req.get("title") or "",
        req_type=req.get("req_type") or "",
        plan_snapshot=req.get("plan_snapshot") or "",
        estimated_scope=req.get("estimated_scope") or "MEDIUM",
        project=proj_obj,
    )
    proj_model_stats = db.get_project_model_token_stats(req["project_id"])
    active_running = db.list_running_requests_for_project(req["project_id"], exclude_req_id=req_id)
    git_preflight = inspect_git_preflight(req.get("project_path") or "", req, active_running=active_running)
    git_diff = get_request_git_diff_status(req)
    parent_req_info = None
    if req.get("parent_request_id"):
        p_row = db.get_change_request(req["parent_request_id"])
        if p_row:
            parent_req_info = {
                "id": p_row["id"],
                "title": p_row["title"],
                "status": p_row["status"],
                "git_mode": p_row.get("git_mode") or "DIRECT",
                "git_branch": p_row.get("git_branch") or "",
                "git_merge_status": p_row.get("git_merge_status") or "",
            }
    child_reqs = db.list_child_requests(req_id)
    return {
        "request": req,
        "messages": messages,
        "refinements": refinements,
        "active_refine_task": active_refine_task,
        "token_summary": token_summary,
        "model_recommendation": model_rec,
        "project_model_stats": proj_model_stats,
        "git_preflight": git_preflight,
        "git_diff": git_diff,
        "parent_request": parent_req_info,
        "child_requests": child_reqs,
    }


@app.put("/api/admin/requests/{req_id}", dependencies=[Depends(require_admin)])
async def api_admin_update_request_draft(req_id: int, body: UpdateRequestDraftIn):
    req = db.get_change_request(req_id)
    if not req:
        raise HTTPException(status_code=404, detail="需求单不存在")
    patch = body.model_dump(exclude_none=True)
    if "title" in patch:
        patch["title"] = patch["title"].strip()
    if "folder_id" in patch and patch["folder_id"]:
        if not db.get_folder(patch["folder_id"]):
            raise HTTPException(status_code=404, detail="目标需求文件夹不存在")
    updated = db.update_change_request(req_id, **patch)
    return {"request": updated}


@app.delete("/api/admin/requests/{req_id}", dependencies=[Depends(require_admin)])
async def api_admin_delete_request(req_id: int):
    if plan_queue.is_request_refining(req_id):
        raise HTTPException(status_code=409, detail="该需求正在进行 AI 方案完善，请稍后再删除")
    ok = db.delete_change_request(req_id)
    if not ok:
        raise HTTPException(status_code=404, detail="需求单不存在")
    return {"ok": True}


@app.post("/api/admin/requests/{req_id}/refine", dependencies=[Depends(require_admin)])
async def api_admin_refine_request(req_id: int, body: AdminRefineIn):
    req = db.get_change_request(req_id)
    if not req:
        raise HTTPException(status_code=404, detail="需求单不存在")
    if plan_queue.is_request_refining(req_id):
        raise HTTPException(status_code=409, detail="当前需求正在进行 AI 技术方案完善，请等待本轮完成。")

    rf = db.add_admin_refinement(
        request_id=req_id,
        role="admin",
        content=body.instruction.strip(),
        meta={"model": body.model.strip()},
    )
    try:
        task = await plan_queue.enqueue_refinement(req_id, model_override=body.model.strip())
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    return {"refinement": rf, "task": plan_queue.get_task_info(task.id)}


@app.post("/api/admin/requests/{req_id}/apply-refinement", dependencies=[Depends(require_admin)])
async def api_admin_apply_refinement(req_id: int, body: ApplyRefinementIn):
    req = db.get_change_request(req_id)
    if not req:
        raise HTTPException(status_code=404, detail="需求单不存在")
    refinements = db.list_admin_refinements(req_id)
    target_rf = None
    if body.refinement_id:
        for r in refinements:
            if r["id"] == body.refinement_id and r["role"] == "assistant":
                target_rf = r
                break
    else:
        for r in reversed(refinements):
            if r["role"] == "assistant":
                target_rf = r
                break
    if not target_rf:
        raise HTTPException(status_code=400, detail="当前尚未生成可供同步的 AI 技术方案")

    messages = db.list_messages(req["session_id"])
    new_prompt = build_default_refined_prompt(
        project_name=req["project_name"],
        project_path=req["project_path"],
        requester_name=req["requester_name"],
        title=req["title"],
        req_type=req["req_type"],
        priority=req["priority"],
        requester_note=req.get("requester_note") or "",
        messages=messages,
        plan_snapshot=req.get("plan_snapshot") or "",
        attachments=req.get("attachments") or [],
        tech_plan=target_rf["content"],
        jira_key=req.get("jira_key") or "",
        jira_url=req.get("jira_url") or "",
        jira_type=req.get("jira_type") or "",
        project_id=req["project_id"],
    )
    updated = db.update_change_request(req_id, refined_prompt=new_prompt)
    return {"request": updated}


@app.post("/api/admin/requests/{req_id}/approve", dependencies=[Depends(require_admin)])
async def api_admin_approve_request(req_id: int, body: ApproveRequestIn):
    req = db.get_change_request(req_id)
    if not req:
        raise HTTPException(status_code=404, detail="需求单不存在")

    title = (body.title or req["title"]).strip()
    refined_prompt = (body.refined_prompt if body.refined_prompt is not None else req["refined_prompt"]).strip()
    selected_model = (body.selected_model or req["selected_model"] or config.get("default_exec_model", "pro")).strip()
    tags = body.tags or ["req-portal", req["req_type"]]

    if not refined_prompt:
        raise HTTPException(status_code=400, detail="执行指令不能为空")

    # Prepare optional Git branch / worktree isolation before creating Antigravity conversation
    git_mode = (body.git_mode or "DIRECT").strip().upper()
    active_running = db.list_running_requests_for_project(req["project_id"], exclude_req_id=req_id)
    try:
        git_info = prepare_request_git_isolation(
            req=req,
            git_mode=git_mode,
            base_branch=body.git_base_branch,
            branch_name=body.git_branch,
            dirty_policy=body.dirty_policy,
            active_running=active_running,
        )
    except AntigravityError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Save refined draft + git isolation info first
    draft_patch: Dict[str, Any] = {
        "title": title,
        "refined_prompt": refined_prompt,
        "selected_model": selected_model,
        **git_info,
    }
    if body.folder_id is not None:
        draft_patch["folder_id"] = body.folder_id.strip()
    db.update_change_request(req_id, **draft_patch)

    git_prefix = build_git_isolation_prompt_prefix(
        git_mode=git_info["git_mode"],
        main_path=req.get("project_path") or "",
        branch_name=git_info["git_branch"],
        worktree_path=git_info["git_worktree_path"],
        base_branch=git_info["git_base_branch"],
    )
    final_dispatch_prompt = git_prefix + refined_prompt

    conv_title = f"[需求#{req_id}] {title}"
    agy_project_id = (req.get("agy_project_id") or "").strip()

    try:
        conv = await agy_client.create_conversation(
            title=conv_title,
            prompt_text=final_dispatch_prompt,
            project_id=agy_project_id,
            model=selected_model,
            tags=tags,
        )
    except AntigravityError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    conv_id = conv.get("id") or ""
    state = conv.get("state") or {}
    run_state = state.get("runState") or "RUN_STATE_RUNNING"
    new_status = "RUNNING" if run_state == "RUN_STATE_RUNNING" else "DISPATCHED"

    updated = db.update_change_request(
        req_id,
        status=new_status,
        agy_conversation_id=conv_id,
        agy_run_state=run_state,
        agy_summary=state.get("summary") or "",
        agy_update_time=state.get("updateTime") or "",
        reject_reason="",
    )

    git_desc = ""
    if git_info["git_mode"] == "WORKTREE":
        git_desc = f"，隔离工作树分支：`{git_info['git_branch']}`"
    elif git_info["git_mode"] == "BRANCH":
        git_desc = f"，独立分支：`{git_info['git_branch']}`"

    db.add_message(
        session_id=req["session_id"],
        role="system",
        content=f"管理员已审核通过请求 **#{req_id}**，已派发至 Antigravity 桌面端开始执行代码修改（模型：`{selected_model}`{git_desc}）。",
        meta={"request_id": req_id, "conversation_id": conv_id, "event": "approved", "git": git_info},
    )

    folder_id = (updated.get("folder_id") if updated else req.get("folder_id")) or ""
    if folder_id:
        db.add_folder_change_log(
            folder_id=folder_id,
            request_id=req_id,
            title=f"审核通过并派发执行 #{req_id}：{title}",
            change_summary=f"已派发至 Antigravity 桌面端（模型：{selected_model}{git_desc}，会话 ID：{conv_id[:12]}...）。",
            author="管理员",
            status=new_status,
        )

    return {"request": updated, "conversation": conv, "git": git_info}


@app.get("/api/admin/requests/{req_id}/git-preflight", dependencies=[Depends(require_admin)])
async def api_admin_request_git_preflight(req_id: int):
    req = db.get_change_request(req_id)
    if not req:
        raise HTTPException(status_code=404, detail="需求单不存在")
    active_running = db.list_running_requests_for_project(req["project_id"], exclude_req_id=req_id)
    return {
        "preflight": inspect_git_preflight(req.get("project_path") or "", req, active_running=active_running),
        "diff": get_request_git_diff_status(req),
    }


@app.post("/api/admin/requests/{req_id}/git-merge", dependencies=[Depends(require_admin)])
async def api_admin_request_git_merge(req_id: int, body: GitMergeRequestIn):
    req = db.get_change_request(req_id)
    if not req:
        raise HTTPException(status_code=404, detail="需求单不存在")
    try:
        res = merge_request_experiment_branch(
            req,
            target_branch=body.target_branch,
            merge_strategy=body.merge_strategy,
            commit_message=body.commit_message,
            cleanup=body.cleanup,
        )
    except AntigravityError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    patch: Dict[str, Any] = {"git_merge_status": "MERGED"}
    if res.get("merge_commit"):
        patch["git_merge_commit"] = res["merge_commit"]
    if res.get("cleaned"):
        patch["git_worktree_path"] = ""
    updated = db.update_change_request(req_id, **patch)
    return {"request": updated, "merge": res}


@app.post("/api/admin/requests/{req_id}/git-discard", dependencies=[Depends(require_admin)])
async def api_admin_request_git_discard(req_id: int):
    req = db.get_change_request(req_id)
    if not req:
        raise HTTPException(status_code=404, detail="需求单不存在")
    try:
        res = discard_request_experiment(req)
    except AntigravityError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    updated = db.update_change_request(req_id, git_merge_status="DISCARDED", git_worktree_path="")
    return {"request": updated, "discard": res}


@app.post("/api/admin/requests/{req_id}/reject", dependencies=[Depends(require_admin)])
async def api_admin_reject_request(req_id: int, body: RejectRequestIn):
    req = db.get_change_request(req_id)
    if not req:
        raise HTTPException(status_code=404, detail="需求单不存在")

    patch_rej: Dict[str, Any] = {
        "status": "REJECTED",
        "reject_reason": body.reason.strip(),
    }
    if body.discard_git and (req.get("git_mode") or "DIRECT") != "DIRECT":
        try:
            discard_request_experiment(req)
            patch_rej["git_merge_status"] = "DISCARDED"
            patch_rej["git_worktree_path"] = ""
        except Exception:
            pass

    updated = db.update_change_request(req_id, **patch_rej)
    db.add_message(
        session_id=req["session_id"],
        role="system",
        content=f"请求 **#{req_id}** 已被管理员退回。\n\n**退回原因**：{body.reason.strip()}\n\n你可以在下方继续补充需求、重新生成方案后再次提交。",
        meta={"request_id": req_id, "event": "rejected"},
    )
    if req.get("folder_id"):
        db.add_folder_change_log(
            folder_id=req["folder_id"],
            request_id=req_id,
            title=f"退回请求 #{req_id}：{req['title']}",
            change_summary=f"退回原因：{body.reason.strip()}",
            author="管理员",
            status="REJECTED",
        )
    return {"request": updated}


@app.post("/api/admin/requests/{req_id}/complete", dependencies=[Depends(require_admin)])
async def api_admin_complete_request(req_id: int, body: CompleteRequestIn):
    req = db.get_change_request(req_id)
    if not req:
        raise HTTPException(status_code=404, detail="需求单不存在")

    merge_res: Optional[Dict[str, Any]] = None
    patch_fields: Dict[str, Any] = {}
    if body.merge_git and (req.get("git_mode") or "DIRECT") != "DIRECT" and (req.get("git_merge_status") or "") != "MERGED":
        try:
            merge_res = merge_request_experiment_branch(
                req,
                target_branch=body.merge_target_branch,
                merge_strategy=body.merge_strategy,
                commit_message=body.merge_commit_message,
                cleanup=body.cleanup_git,
            )
            patch_fields["git_merge_status"] = "MERGED"
            if merge_res.get("merge_commit"):
                patch_fields["git_merge_commit"] = merge_res["merge_commit"]
            if merge_res.get("cleaned"):
                patch_fields["git_worktree_path"] = ""
        except AntigravityError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    note = body.note.strip()
    patch_fields.update({"status": "COMPLETED", "complete_note": note})
    if body.release_id is not None:
        rid_clean = body.release_id.strip()
        if rid_clean and not db.get_release(rid_clean):
            raise HTTPException(status_code=404, detail="目标版本不存在")
        patch_fields["release_id"] = rid_clean
    updated = db.update_change_request(req_id, **patch_fields)
    extra = f"\n\n**验收说明**：{note}" if note else ""
    if merge_res and merge_res.get("merged"):
        extra += f"\n\n**分支合入**：已合并 `{req.get('git_branch')}` → `{merge_res.get('target_branch')}`（commit `{merge_res.get('merge_commit')}`）"
    db.add_message(
        session_id=req["session_id"],
        role="system",
        content=f"请求 **#{req_id}（{req['title']}）** 已验收并标记为「已完成」。{extra}",
        meta={"request_id": req_id, "event": "completed", "merge": merge_res or {}},
    )
    if req.get("folder_id"):
        summary_parts = []
        if note:
            summary_parts.append(f"验收说明：{note}")
        if merge_res and merge_res.get("merged"):
            summary_parts.append(f"代码合入：{merge_res.get('message')}")
        if req.get("agy_summary"):
            summary_parts.append(f"改动摘要：{req['agy_summary']}")
        db.add_folder_change_log(
            folder_id=req["folder_id"],
            request_id=req_id,
            title=f"验收完成 #{req_id}：{req['title']}",
            change_summary="\n".join(summary_parts) or "管理员已验收并确认代码改动完成。",
            author="管理员",
            status="COMPLETED",
        )
    return {"request": updated, "merge": merge_res}


@app.post("/api/admin/requests/{req_id}/sync", dependencies=[Depends(require_admin)])
async def api_admin_sync_request(req_id: int):
    req = db.get_change_request(req_id)
    if not req:
        raise HTTPException(status_code=404, detail="需求单不存在")
    if not req.get("agy_conversation_id"):
        return {"request": req, "message": "该需求尚未派发到 Antigravity"}
    try:
        updated = await _sync_single_request(req)
    except AntigravityError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"request": updated}


# ---------------- Admin Project Management APIs ----------------

@app.get("/api/admin/projects", dependencies=[Depends(require_admin)])
async def api_admin_list_projects():
    return {"projects": db.list_projects(enabled_only=False)}


@app.post("/api/admin/projects", dependencies=[Depends(require_admin)])
async def api_admin_create_project(body: ProjectUpsertIn):
    p = Path(body.local_path.strip())
    if not p.exists() or not p.is_dir():
        raise HTTPException(status_code=400, detail=f"本地目录不存在：{body.local_path}")
    project = db.upsert_project(
        name=body.name.strip(),
        local_path=str(p.resolve()),
        antigravity_project_id=body.antigravity_project_id.strip(),
        description=body.description.strip(),
        enabled=body.enabled,
    )
    return {"project": project}


@app.patch("/api/admin/projects/{project_id}", dependencies=[Depends(require_admin)])
async def api_admin_patch_project(project_id: str, body: ProjectPatchIn):
    existing = db.get_project(project_id)
    if not existing:
        raise HTTPException(status_code=404, detail="项目不存在")
    patch = body.model_dump(exclude_none=True)
    if "local_path" in patch:
        p = Path(patch["local_path"].strip())
        if not p.exists() or not p.is_dir():
            raise HTTPException(status_code=400, detail=f"本地目录不存在：{patch['local_path']}")
        patch["local_path"] = str(p.resolve())
    updated = db.update_project_fields(project_id, patch)
    return {"project": updated}


@app.delete("/api/admin/projects/{project_id}", dependencies=[Depends(require_admin)])
async def api_admin_delete_project(project_id: str):
    ok = db.delete_project(project_id)
    if not ok:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {"ok": True}


@app.get("/api/admin/projects/scan-local", dependencies=[Depends(require_admin)])
async def api_admin_scan_local():
    existing_paths = {p["local_path"].lower() for p in db.list_projects(enabled_only=False)}
    candidates = scan_local_projects(existing_paths)
    return {"candidates": candidates, "scan_roots": config.get("scan_roots", [])}


@app.post("/api/admin/projects/import-local", dependencies=[Depends(require_admin)])
async def api_admin_import_local(body: ImportLocalIn):
    imported = []
    for item in body.items:
        lp = (item.get("local_path") or "").strip()
        name = (item.get("name") or Path(lp).name).strip()
        if not lp or not Path(lp).is_dir():
            continue
        proj = db.upsert_project(
            name=name,
            local_path=str(Path(lp).resolve()),
            description=(item.get("description") or "").strip(),
            enabled=bool(item.get("enabled", False)),
        )
        imported.append(proj)
    return {"imported": imported, "count": len(imported)}


@app.get("/api/admin/projects/discover-agy", dependencies=[Depends(require_admin)])
async def api_admin_discover_agy_projects():
    try:
        items = await agy_client.discover_antigravity_projects()
    except AntigravityError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    # Mark which projectIds are already bound
    projects = db.list_projects(enabled_only=False)
    bound_map = {
        p["antigravity_project_id"]: {"id": p["id"], "name": p["name"]}
        for p in projects
        if p.get("antigravity_project_id")
    }
    for it in items:
        it["bound_project"] = bound_map.get(it["project_id"])
    return {"antigravity_projects": items}


# ---------------- Admin Per-Project Prompts & Skills APIs ----------------

@app.get("/api/admin/projects/{project_id}/prompts", dependencies=[Depends(require_admin)])
async def api_admin_get_project_prompts(project_id: str):
    project = db.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    skills = db.list_project_skills(project_id, enabled_only=False)
    return {
        "project": project,
        "plan_prompt": project.get("plan_prompt") or "",
        "refine_prompt": project.get("refine_prompt") or "",
        "exec_prompt": project.get("exec_prompt") or "",
        "release_prompt": project.get("release_prompt") or "",
        "bound_skills": project.get("bound_skills") or [],
        "default_plan_model": project.get("default_plan_model") or "",
        "default_exec_model": project.get("default_exec_model") or "",
        "custom_skills": skills,
    }


@app.put("/api/admin/projects/{project_id}/prompts", dependencies=[Depends(require_admin)])
async def api_admin_update_project_prompts(project_id: str, body: ProjectPromptsUpdateIn):
    if not db.get_project(project_id):
        raise HTTPException(status_code=404, detail="项目不存在")
    clean_bound = []
    seen_p: set[str] = set()
    for b in body.bound_skills:
        p = str((b or {}).get("path") or "").strip()
        if not p or p.lower() in seen_p:
            continue
        seen_p.add(p.lower())
        clean_bound.append(
            {
                "name": str((b or {}).get("name") or Path(p).parent.name).strip(),
                "path": p,
                "description": str((b or {}).get("description") or "").strip(),
                "scope": str((b or {}).get("scope") or "").strip(),
            }
        )
    update_map: Dict[str, Any] = {
        "plan_prompt": body.plan_prompt.strip(),
        "refine_prompt": body.refine_prompt.strip(),
        "exec_prompt": body.exec_prompt.strip(),
        "release_prompt": body.release_prompt.strip(),
        "bound_skills": clean_bound,
    }
    if body.default_plan_model is not None:
        update_map["default_plan_model"] = body.default_plan_model.strip()
    if body.default_exec_model is not None:
        update_map["default_exec_model"] = body.default_exec_model.strip()
    updated = db.update_project_fields(project_id, update_map)
    return {"project": updated}


@app.get("/api/admin/projects/{project_id}/skills/discover", dependencies=[Depends(require_admin)])
async def api_admin_discover_project_skills(project_id: str):
    project = db.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    available = discover_available_skills(project.get("local_path") or "")
    return {"skills": available}


@app.post("/api/admin/projects/{project_id}/skills", dependencies=[Depends(require_admin)])
async def api_admin_create_project_skill(project_id: str, body: ProjectSkillCreateIn):
    if not db.get_project(project_id):
        raise HTTPException(status_code=404, detail="项目不存在")
    skill = db.create_project_skill(
        project_id=project_id,
        name=body.name,
        description=body.description,
        content=body.content,
        stages=body.stages,
        enabled=body.enabled,
    )
    return {"skill": skill}


@app.patch("/api/admin/projects/{project_id}/skills/{skill_id}", dependencies=[Depends(require_admin)])
async def api_admin_update_project_skill(project_id: str, skill_id: str, body: ProjectSkillUpdateIn):
    existing = db.get_project_skill(skill_id)
    if not existing or existing["project_id"] != project_id:
        raise HTTPException(status_code=404, detail="Skill 不存在")
    patch = body.model_dump(exclude_none=True)
    updated = db.update_project_skill(skill_id, **patch)
    return {"skill": updated}


@app.delete("/api/admin/projects/{project_id}/skills/{skill_id}", dependencies=[Depends(require_admin)])
async def api_admin_delete_project_skill(project_id: str, skill_id: str):
    existing = db.get_project_skill(skill_id)
    if not existing or existing["project_id"] != project_id:
        raise HTTPException(status_code=404, detail="Skill 不存在")
    db.delete_project_skill(skill_id)
    return {"ok": True}


# ---------------- Admin Token Usage Analytics APIs ----------------

@app.get("/api/admin/tokens/analytics", dependencies=[Depends(require_admin)])
async def api_admin_token_analytics(
    days: int = Query(default=30, ge=0, le=3650),
    project_id: str = Query(default=""),
):
    return db.get_token_analytics(days=days, project_id=project_id.strip())


@app.post("/api/admin/tokens/backfill", dependencies=[Depends(require_admin)])
async def api_admin_token_backfill():
    """Backfill DESKTOP_EXEC token usage for all historical dispatched change requests from local transcript.jsonl."""
    all_reqs = db.list_change_requests(status="ALL", limit=500)
    scanned = 0
    synced = 0
    for req in all_reqs:
        if not (req.get("agy_conversation_id") or "").strip():
            continue
        scanned += 1
        try:
            if _sync_desktop_tokens_for_request(req):
                synced += 1
        except Exception:
            pass
    return {"ok": True, "scanned": scanned, "synced": synced}


@app.get("/api/admin/tokens/export", dependencies=[Depends(require_admin)])
async def api_admin_token_export_csv(
    days: int = Query(default=30, ge=0, le=3650),
    project_id: str = Query(default=""),
):
    csv_text = db.export_token_usage_csv(days=days, project_id=project_id.strip())
    return StreamingResponse(
        io.BytesIO(csv_text.encode("utf-8")),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="agy-token-usage.csv"'},
    )


# ---------------- Admin Version / Release Management APIs ----------------

@app.get("/api/admin/releases", dependencies=[Depends(require_admin)])
async def api_admin_list_releases(
    project_id: Optional[str] = Query(default=None),
    status: str = Query(default="ALL"),
):
    return {"releases": db.list_releases(project_id=(project_id or "").strip() or None, status=status)}


@app.get("/api/admin/releases/candidates", dependencies=[Depends(require_admin)])
async def api_admin_release_candidates(
    project_id: str = Query(...),
    include_release_id: str = Query(default=""),
):
    proj = db.get_project(project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="项目不存在")
    candidates = db.list_candidate_requests_for_release(project_id, include_release_id=include_release_id.strip())
    completed_cands = [c for c in candidates if c.get("status") == "COMPLETED"]
    suggestion = db.suggest_next_version(project_id, completed_cands or candidates)
    release_skills = [
        s for s in db.list_project_skills(project_id, enabled_only=True)
        if (s.get("stages") or "ALL").upper() in ("ALL", "RELEASE")
    ]
    git_info = get_git_repo_info(proj.get("local_path") or "")
    return {
        "candidates": candidates,
        "suggestion": suggestion,
        "release_prompt": proj.get("release_prompt") or "",
        "release_skills": release_skills,
        "git": git_info,
    }


@app.post("/api/admin/releases", dependencies=[Depends(require_admin)])
async def api_admin_create_release(body: ReleaseCreateIn):
    proj = db.get_project(body.project_id)
    if not proj:
        raise HTTPException(status_code=404, detail="目标项目不存在")
    rel = db.create_release(
        project_id=body.project_id,
        version=body.version,
        title=body.title,
        description=body.description,
        status=body.status,
        artifact_path=body.artifact_path,
        request_ids=body.request_ids,
    )
    reqs = db.list_release_requests(rel["id"])
    default_pack_prompt = build_release_pack_prompt(rel, reqs)
    rel = db.update_release(rel["id"], pack_prompt=default_pack_prompt) or rel
    return {"release": rel}


@app.get("/api/admin/releases/{release_id}", dependencies=[Depends(require_admin)])
async def api_admin_get_release_detail(release_id: str):
    rel = db.get_release(release_id)
    if not rel:
        raise HTTPException(status_code=404, detail="版本记录不存在")
    reqs = db.list_release_requests(release_id)
    proj = db.get_project(rel["project_id"])
    total_tokens = db.get_release_token_total(reqs)
    notes = db.generate_release_notes(rel, reqs, total_tokens=total_tokens)
    release_skills = [
        s for s in db.list_project_skills(rel["project_id"], enabled_only=True)
        if (s.get("stages") or "ALL").upper() in ("ALL", "RELEASE")
    ]
    git_info = get_git_repo_info(rel.get("project_path") or "")
    fresh_pack_prompt = build_release_pack_prompt(rel, reqs)
    if not (rel.get("pack_prompt") or "").strip():
        rel["pack_prompt"] = fresh_pack_prompt
    return {
        "release": rel,
        "requests": reqs,
        "total_tokens": total_tokens,
        "notes": notes,
        "release_prompt": (proj.get("release_prompt") or "") if proj else "",
        "release_skills": release_skills,
        "fresh_pack_prompt": fresh_pack_prompt,
        "git": git_info,
    }


@app.patch("/api/admin/releases/{release_id}", dependencies=[Depends(require_admin)])
async def api_admin_update_release(release_id: str, body: ReleaseUpdateIn):
    if not db.get_release(release_id):
        raise HTTPException(status_code=404, detail="版本记录不存在")
    patch = body.model_dump(exclude_none=True)
    req_ids = patch.pop("request_ids", None)
    updated = db.update_release(release_id, request_ids=req_ids, **patch)
    return {"release": updated}


@app.post("/api/admin/releases/{release_id}/publish", dependencies=[Depends(require_admin)])
async def api_admin_publish_release(release_id: str, body: ReleasePublishIn):
    rel = db.get_release(release_id)
    if not rel:
        raise HTTPException(status_code=404, detail="版本记录不存在")

    reqs = db.list_release_requests(release_id)
    git_res: Dict[str, Any] = {"ok": False, "skipped": True}
    patch: Dict[str, Any] = {
        "status": "RELEASED",
        "released_at": db.utc_now(),
    }
    if body.artifact_path is not None:
        patch["artifact_path"] = body.artifact_path.strip()

    git_info = get_git_repo_info(rel.get("project_path") or "")
    if git_info.get("is_git"):
        patch["git_branch"] = git_info.get("branch") or ""
        patch["git_commit"] = git_info.get("commit") or ""

    if body.create_git_tag:
        tname = (body.tag_name or rel["version"]).strip()
        tmsg = (body.tag_message or f"Release {rel['version']}: {rel.get('title') or ''} ({len(reqs)} requirements)").strip()
        git_res = create_local_git_tag(rel.get("project_path") or "", tname, tmsg)
        if not git_res.get("ok"):
            raise HTTPException(status_code=400, detail=git_res.get("error") or "打本地 Git Tag 失败")
        patch["git_tag"] = git_res["tag"]
        patch["git_branch"] = git_res.get("branch") or patch.get("git_branch", "")
        patch["git_commit"] = git_res.get("commit") or patch.get("git_commit", "")

    updated = db.update_release(release_id, **patch)
    # Also append release log into any related requirement folders
    seen_folders: set[str] = set()
    for r in reqs:
        fid = (r.get("folder_id") or "").strip()
        if fid and fid not in seen_folders:
            seen_folders.add(fid)
            db.add_folder_change_log(
                folder_id=fid,
                title=f"版本发布 {rel['version']}：{rel.get('title') or rel['project_name']}",
                change_summary=f"包含 {len(reqs)} 条需求" + (f"，已打本地 Git Tag `{patch['git_tag']}`" if patch.get("git_tag") else ""),
                author="管理员",
                status="COMPLETED",
            )
    return {"release": updated, "git_tag_result": git_res}


@app.post("/api/admin/releases/{release_id}/git-tag", dependencies=[Depends(require_admin)])
async def api_admin_release_git_tag(release_id: str, body: ReleasePublishIn):
    rel = db.get_release(release_id)
    if not rel:
        raise HTTPException(status_code=404, detail="版本记录不存在")
    reqs = db.list_release_requests(release_id)
    tname = (body.tag_name or rel["version"]).strip()
    tmsg = (body.tag_message or f"Release {rel['version']}: {rel.get('title') or ''} ({len(reqs)} requirements)").strip()
    git_res = create_local_git_tag(rel.get("project_path") or "", tname, tmsg)
    if not git_res.get("ok"):
        raise HTTPException(status_code=400, detail=git_res.get("error") or "打本地 Git Tag 失败")
    updated = db.update_release(
        release_id,
        git_tag=git_res["tag"],
        git_branch=git_res.get("branch") or "",
        git_commit=git_res.get("commit") or "",
    )
    return {"release": updated, "git_tag_result": git_res}


@app.post("/api/admin/releases/{release_id}/dispatch-pack", dependencies=[Depends(require_admin)])
async def api_admin_dispatch_release_pack(release_id: str, body: ReleaseDispatchPackIn):
    """Dispatch a release packaging / version bump task to Antigravity Desktop using the project's release_prompt & skills."""
    rel = db.get_release(release_id)
    if not rel:
        raise HTTPException(status_code=404, detail="版本记录不存在")
    reqs = db.list_release_requests(release_id)
    prompt = (body.pack_prompt or rel.get("pack_prompt") or build_release_pack_prompt(rel, reqs)).strip()
    proj = db.get_project(rel["project_id"])
    selected_model = (
        (body.selected_model or "").strip()
        or (config.get("model_preset_light") or "").strip()
        or "flash"
    )
    conv_title = f"[发版打包 {rel['version']}] {rel.get('title') or rel['project_name']}"
    try:
        conv = await agy_client.create_conversation(
            title=conv_title,
            prompt_text=prompt,
            project_id=rel.get("agy_project_id") or "",
            model=selected_model,
            tags=["req-portal", "release-pack", rel["version"]],
        )
    except AntigravityError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    conv_id = conv.get("id") or ""
    run_state = (conv.get("state") or {}).get("runState") or "RUN_STATE_RUNNING"
    updated = db.update_release(
        release_id,
        pack_prompt=prompt,
        agy_conversation_id=conv_id,
        agy_run_state=run_state,
    )
    return {"release": updated, "conversation": conv, "selected_model": selected_model}


@app.get("/api/admin/releases/{release_id}/export", dependencies=[Depends(require_admin)])
async def api_admin_export_release_notes(
    release_id: str,
    kind: str = Query(default="user"),
):
    rel = db.get_release(release_id)
    if not rel:
        raise HTTPException(status_code=404, detail="版本记录不存在")
    reqs = db.list_release_requests(release_id)
    total_tokens = db.get_release_token_total(reqs)
    notes = db.generate_release_notes(rel, reqs, total_tokens=total_tokens)
    md = notes["dev_notes"] if kind == "dev" else notes["user_notes"]
    safe_ver = re.sub(r"[^a-zA-Z0-9._-]+", "_", rel["version"])
    fname = f"ReleaseNotes_{safe_ver}_{'dev' if kind == 'dev' else 'user'}.md"
    return StreamingResponse(
        io.BytesIO(md.encode("utf-8")),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.delete("/api/admin/releases/{release_id}", dependencies=[Depends(require_admin)])
async def api_admin_delete_release(release_id: str):
    ok = db.delete_release(release_id)
    if not ok:
        raise HTTPException(status_code=404, detail="版本记录不存在")
    return {"ok": True}


# ---------------- Admin Settings APIs ----------------

@app.get("/api/admin/settings", dependencies=[Depends(require_admin)])
async def api_admin_get_settings():
    conn_status = await agy_client.check_connection()
    cli_models = await list_cli_models(force_refresh=False)
    port = config.get("port", 8765)
    return {
        "settings": config.public_settings(),
        "antigravity": conn_status,
        "cli_models": cli_models,
        "lan_urls": [f"http://{ip}:{port}" for ip in get_lan_ips()],
    }


@app.get("/api/admin/models", dependencies=[Depends(require_admin)])
async def api_admin_list_models(refresh: bool = Query(default=False)):
    models = await list_cli_models(force_refresh=refresh)
    return {"cli_models": models}


@app.put("/api/admin/settings", dependencies=[Depends(require_admin)])
async def api_admin_update_settings(body: SettingsUpdateIn):
    patch = body.model_dump(exclude_none=True)
    if "scan_roots" in patch:
        patch["scan_roots"] = [r.strip() for r in patch["scan_roots"] if r.strip()]
    config.update(patch)
    return {"settings": config.public_settings()}


@app.put("/api/admin/settings/credentials", dependencies=[Depends(require_admin)])
async def api_admin_update_credentials(body: CredentialsUpdateIn):
    config.set_ls_credentials(body.ls_address, body.csrf_token)
    conn_status = await agy_client.check_connection()
    return {"antigravity": conn_status, "settings": config.public_settings()}


@app.put("/api/admin/settings/jira", dependencies=[Depends(require_admin)])
async def api_admin_update_jira_settings(body: JiraSettingsUpdateIn):
    config.update_jira_config(body.model_dump(exclude_none=True))
    return {"settings": config.public_settings()}


@app.post("/api/admin/settings/jira/test", dependencies=[Depends(require_admin)])
async def api_admin_test_jira(body: JiraTestIn):
    res = await test_jira_connection(sample_issue_key=body.sample_issue_key)
    return res


@app.put("/api/admin/settings/password", dependencies=[Depends(require_admin)])
async def api_admin_update_password(body: PasswordUpdateIn):
    if not config.verify_admin_password(body.current_password):
        raise HTTPException(status_code=400, detail="当前密码不正确")
    config.set_admin_password(body.new_password)
    return {"ok": True}
