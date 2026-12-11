import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from . import db
from .antigravity import AntigravityError, run_admin_refinement, run_plan_analysis
from .config import config


@dataclass
class PlanTask:
    id: str
    kind: str  # "plan" | "refine"
    session_id: str = ""
    request_id: Optional[int] = None
    model_override: str = ""
    status: str = "QUEUED"  # QUEUED | RUNNING | DONE | ERROR
    error: str = ""
    created_at: str = field(default_factory=db.utc_now)
    started_at: str = ""
    finished_at: str = ""


class PlanQueueManager:
    """In-process concurrency-limited queue for Stage-1 colleague plans & Admin review refinements."""

    def __init__(self) -> None:
        self._tasks: Dict[str, PlanTask] = {}
        self._waiting: List[str] = []
        self._running: set[str] = set()
        self._lock = asyncio.Lock()

    def is_session_busy(self, session_id: str) -> bool:
        for tid in list(self._running) + list(self._waiting):
            t = self._tasks.get(tid)
            if t and t.kind == "plan" and t.session_id == session_id and t.status in ("QUEUED", "RUNNING"):
                return True
        return False

    def is_request_refining(self, request_id: int) -> bool:
        for tid in list(self._running) + list(self._waiting):
            t = self._tasks.get(tid)
            if t and t.kind == "refine" and t.request_id == request_id and t.status in ("QUEUED", "RUNNING"):
                return True
        return False

    async def enqueue(self, session_id: str) -> PlanTask:
        async with self._lock:
            if self.is_session_busy(session_id):
                raise ValueError("当前对话正在分析中，请等待本轮方案返回后再发送新消息。")

            task = PlanTask(id=uuid.uuid4().hex[:12], kind="plan", session_id=session_id)
            self._tasks[task.id] = task
            self._waiting.append(task.id)
            db.update_session(session_id, active_task_id=task.id)
            self._schedule_locked()
            return task

    async def enqueue_refinement(self, request_id: int, model_override: str = "") -> PlanTask:
        async with self._lock:
            if self.is_request_refining(request_id):
                raise ValueError("当前需求正在进行 AI 技术方案完善，请稍候...")

            task = PlanTask(
                id=uuid.uuid4().hex[:12],
                kind="refine",
                request_id=request_id,
                model_override=(model_override or "").strip(),
            )
            self._tasks[task.id] = task
            self._waiting.append(task.id)
            db.update_change_request(request_id, active_refine_task_id=task.id)
            self._schedule_locked()
            return task

    def _schedule_locked(self) -> None:
        max_conc = max(1, int(config.get("max_concurrent_plans", 2)))
        while len(self._running) < max_conc and self._waiting:
            next_id = self._waiting.pop(0)
            task = self._tasks.get(next_id)
            if not task:
                continue
            task.status = "RUNNING"
            task.started_at = db.utc_now()
            self._running.add(next_id)
            asyncio.create_task(self._run_worker(next_id))

    async def _run_worker(self, task_id: str) -> None:
        task = self._tasks[task_id]
        try:
            if task.kind == "plan":
                await self._execute_colleague_plan(task)
            else:
                await self._execute_admin_refinement(task)
            task.status = "DONE"
            task.finished_at = db.utc_now()
        except Exception as exc:
            err_msg = str(exc)
            task.status = "ERROR"
            task.error = err_msg
            task.finished_at = db.utc_now()
            if task.kind == "plan":
                db.add_message(
                    session_id=task.session_id,
                    role="system",
                    content=f"方案生成失败：{err_msg}",
                    meta={"task_id": task_id, "is_error": True},
                )
                db.update_session(task.session_id, active_task_id="")
            elif task.request_id is not None:
                db.add_admin_refinement(
                    request_id=task.request_id,
                    role="system",
                    content=f"技术方案完善失败：{err_msg}",
                    meta={"task_id": task_id, "is_error": True},
                )
                db.update_change_request(task.request_id, active_refine_task_id="")
        finally:
            async with self._lock:
                self._running.discard(task_id)
                self._schedule_locked()
                self._prune_old_locked()

    async def _execute_colleague_plan(self, task: PlanTask) -> None:
        session = db.get_session(task.session_id)
        if not session:
            raise AntigravityError("会话不存在或已被删除。")
        messages = db.list_messages(task.session_id)
        dialogue = [m for m in messages if m["role"] in ("user", "assistant")]
        plan_md, telemetry = await run_plan_analysis(session, dialogue)

        if telemetry and int(telemetry.get("total_tokens") or 0) > 0:
            try:
                db.upsert_token_usage(
                    stage="USER_PLAN",
                    project_id=session.get("project_id") or "",
                    user_id=session.get("user_id") or "",
                    requester_name=session.get("requester_name") or "",
                    session_id=session["id"],
                    folder_id=session.get("folder_id") or "",
                    source_key=f"plan:{task.id}",
                    conversation_id=telemetry.get("conversation_id") or "",
                    model=telemetry.get("model") or "",
                    input_tokens=telemetry.get("input_tokens") or 0,
                    cache_read_tokens=telemetry.get("cache_read_tokens") or 0,
                    output_tokens=telemetry.get("output_tokens") or 0,
                    thinking_tokens=telemetry.get("thinking_tokens") or 0,
                    total_tokens=telemetry.get("total_tokens") or 0,
                    turns=telemetry.get("turns") or 1,
                    duration_seconds=telemetry.get("duration_seconds") or 0.0,
                )
            except Exception:
                pass

        db.add_message(
            session_id=task.session_id,
            role="assistant",
            content=plan_md,
            meta={"task_id": task.id, "mode": "plan", "usage": telemetry or {}},
        )
        db.update_session(
            task.session_id,
            latest_plan=plan_md,
            active_task_id="",
            status="CHATTING",
        )

    async def _execute_admin_refinement(self, task: PlanTask) -> None:
        assert task.request_id is not None
        req = db.get_change_request(task.request_id)
        if not req:
            raise AntigravityError("需求单不存在或已被删除。")
        colleague_msgs = db.list_messages(req["session_id"])
        refinements = [
            r for r in db.list_admin_refinements(task.request_id) if r["role"] in ("admin", "assistant")
        ]
        tech_md, telemetry = await run_admin_refinement(
            req=req,
            colleague_messages=colleague_msgs,
            refinements=refinements,
            model_override=task.model_override,
        )

        if telemetry and int(telemetry.get("total_tokens") or 0) > 0:
            try:
                db.upsert_token_usage(
                    stage="ADMIN_REFINE",
                    project_id=req.get("project_id") or "",
                    user_id=req.get("user_id") or "",
                    requester_name=req.get("requester_name") or "",
                    session_id=req.get("session_id") or "",
                    request_id=req["id"],
                    folder_id=req.get("folder_id") or "",
                    source_key=f"refine:{task.id}",
                    conversation_id=telemetry.get("conversation_id") or "",
                    model=telemetry.get("model") or "",
                    input_tokens=telemetry.get("input_tokens") or 0,
                    cache_read_tokens=telemetry.get("cache_read_tokens") or 0,
                    output_tokens=telemetry.get("output_tokens") or 0,
                    thinking_tokens=telemetry.get("thinking_tokens") or 0,
                    total_tokens=telemetry.get("total_tokens") or 0,
                    turns=telemetry.get("turns") or 1,
                    duration_seconds=telemetry.get("duration_seconds") or 0.0,
                )
            except Exception:
                pass

        db.add_admin_refinement(
            request_id=task.request_id,
            role="assistant",
            content=tech_md,
            meta={"task_id": task.id, "mode": "admin_refine", "usage": telemetry or {}},
        )
        db.update_change_request(task.request_id, active_refine_task_id="")

    def _prune_old_locked(self) -> None:
        if len(self._tasks) <= 200:
            return
        done_ids = [
            tid
            for tid, t in self._tasks.items()
            if t.status in ("DONE", "ERROR") and tid not in self._running and tid not in self._waiting
        ]
        for tid in done_ids[:-100]:
            self._tasks.pop(tid, None)

    def get_task_info(self, task_id: str) -> Optional[Dict[str, Any]]:
        if not task_id:
            return None
        task = self._tasks.get(task_id)
        if not task:
            return None
        queue_pos = 0
        if task.status == "QUEUED" and task_id in self._waiting:
            queue_pos = self._waiting.index(task_id) + 1
        return {
            "id": task.id,
            "kind": task.kind,
            "session_id": task.session_id,
            "request_id": task.request_id,
            "status": task.status,
            "queue_position": queue_pos,
            "error": task.error,
            "created_at": task.created_at,
            "started_at": task.started_at,
            "finished_at": task.finished_at,
        }

    def get_summary(self) -> Dict[str, Any]:
        return {
            "running": len(self._running),
            "queued": len(self._waiting),
            "max_concurrent": max(1, int(config.get("max_concurrent_plans", 2))),
        }


plan_queue = PlanQueueManager()
