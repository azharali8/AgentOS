"""AgentOS API v1 — Unified Tasks routes."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.app.auth.service import AuthenticatedUser, UserRole, get_current_user, require_role
from backend.app.models.multi_agent import AgentType
from backend.app.models.task import TaskStatus
from backend.app.security.rate_limit import RateLimiter
from backend.app.services.event_service import EventService
from backend.app.services.task_service import TaskService
from backend.app.services.workspace_transition import (
    admit_workspace_task,
    release_workspace_task,
    workspace_transition,
)

tasks_v1 = APIRouter(prefix="/tasks", tags=["v1-tasks"])


class TaskCreateRequestV1(BaseModel):
    project_id: Optional[str] = None
    conversation_id: Optional[str] = None
    task: str = Field(..., min_length=3, description="Task prompt or instruction")
    context: Dict[str, Any] = Field(default_factory=dict, description="Context metadata")
    priority: int = Field(default=1, ge=1, le=10, description="Priority")
    requested_agent: Optional[str] = Field(default=None, description="Target agent name")
    execution_mode: str = Field(default="autonomous", description="Execution mode")
    auto_start: bool = Field(default=True, description="Start Supervisor execution automatically")
    sync: bool = Field(default=False, description="Run synchronously if True")
    metadata: Dict[str, Any] = Field(default_factory=dict)


class TaskResponseV1(BaseModel):
    task_id: str
    status: str
    instruction: str
    created_at: datetime
    updated_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    result_summary: Optional[str] = None
    request_id: Optional[str] = None
    error: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


@tasks_v1.post("", response_model=TaskResponseV1, status_code=201)
@workspace_transition
def create_task(req: TaskCreateRequestV1, user: AuthenticatedUser = Depends(require_role(UserRole.USER))):
    """
    Submit a task to the AgentOS execution platform and start the real Supervisor/LangGraph execution.
    """
    RateLimiter.check_rate_limit(f"task_create:{user.user_id}")
    from backend.app.services.project_service import ProjectService
    if req.conversation_id and not req.project_id:
        raise HTTPException(400, "Conversation requires a project")
    if req.project_id:
        ProjectService.validate_submission(req.project_id, req.conversation_id, user.user_id)
    
    from backend.app.models.task import TaskRequest
    from backend.app.services.task_context import instruction_with_context
    req.task = instruction_with_context(req.task, req.context.get("attachments"))
    task_req = TaskRequest(instruction=req.task)
    task_record = TaskService.create_task(request=task_req)
    if req.project_id:
        ProjectService.attach_task(task_record.task_id, req.project_id, req.conversation_id, user.user_id, req.task)
    from backend.app.services.local_model_settings import model_preference
    from backend.app.db.database import get_db_session
    from backend.app.db.models import TaskModel
    selection = model_preference(user.user_id)
    with get_db_session() as db:
        record = db.get(TaskModel, task_record.task_id)
        record.task_metadata = {**(record.task_metadata or {}), 'model_selection': selection, 'model_owner': user.user_id}

    
    EventService.record_event(
        task_id=task_record.task_id,
        event_type="TASK_CREATED",
        payload={
            "instruction": req.task,
            "owner": user.user_id,
            "priority": req.priority,
            "execution_mode": req.execution_mode,
            "requested_agent": req.requested_agent,
        }
    )

    if req.auto_start:
        import threading
        from backend.app.services.multi_agent_service import MultiAgentService
        # Admission happens while this route holds workspace_transition_lock.
        # A concurrent root change will now see the reservation before the
        # worker is made runnable.
        admit_workspace_task(task_record.task_id)
        def _execute_bg():
            try:
                # Use MultiAgentService with existing task ID
                TaskService.update_task_status(task_record.task_id, TaskStatus.PLANNING)
                graph = MultiAgentService.start_task(instruction=req.task, sync=True, task_id=task_record.task_id)
            except Exception as e:
                try:
                    TaskService.set_error(task_record.task_id, str(e))
                finally:
                    release_workspace_task(task_record.task_id)

        if req.sync:
            _execute_bg()
            task_record = TaskService.get_task(task_record.task_id) or task_record
        else:
            try:
                threading.Thread(target=_execute_bg, daemon=True, name=f"task-exec-{task_record.task_id[:8]}").start()
            except Exception as exc:
                try:
                    TaskService.set_error(task_record.task_id, str(exc))
                finally:
                    release_workspace_task(task_record.task_id)
                raise HTTPException(500, "Could not start task worker.") from exc
    
    return TaskResponseV1(
        task_id=task_record.task_id,
        status="PENDING" if not req.sync else (task_record.status.value if hasattr(task_record.status, "value") else str(task_record.status)),
        instruction=task_record.user_request,
        created_at=task_record.created_at,
        updated_at=task_record.started_at,
        completed_at=task_record.completed_at,
        result_summary=task_record.final_response,
        request_id=str(uuid.uuid4()),
        error=task_record.error,
        metadata=(TaskService.get_task(task_record.task_id).metadata or {}),
    )


@tasks_v1.get("", response_model=List[TaskResponseV1])
def list_tasks(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: AuthenticatedUser = Depends(get_current_user),
):
    """List tasks filtered with ownership isolation."""
    tasks = TaskService.list_tasks(limit=limit, offset=offset)
    user_tasks = [
        t for t in tasks 
        if (t.metadata or {}).get("project_owner", user.user_id) == user.user_id
        and (user.role == UserRole.ADMIN or getattr(t, "user_id", None) in (None, user.user_id))
    ]
    return [
        TaskResponseV1(
            task_id=t.task_id,
            status=t.status.value if hasattr(t.status, "value") else str(t.status),
            instruction=t.user_request,
            created_at=t.created_at,
            updated_at=t.started_at,
            completed_at=t.completed_at,
            result_summary=t.final_response,
            error=t.error,
        )
        for t in user_tasks
    ]


@tasks_v1.get("/{task_id}", response_model=TaskResponseV1)
def get_task(task_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    """Get single task details with ownership authorization check."""
    from backend.app.services.project_service import ProjectService
    ProjectService.task_scope(task_id, user.user_id)
    task = TaskService.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    
    if user.role != UserRole.ADMIN and getattr(task, "user_id", None) not in (None, user.user_id):
        raise HTTPException(status_code=403, detail="Unauthorized access to private task")
        
    return TaskResponseV1(
        task_id=task.task_id,
        status=task.status.value if hasattr(task.status, "value") else str(task.status),
        instruction=task.user_request,
        created_at=task.created_at,
        updated_at=task.started_at,
        completed_at=task.completed_at,
        result_summary=task.final_response,
        error=task.error,
        metadata=task.metadata or {},
    )


@tasks_v1.get("/{task_id}/status")
def get_task_status(task_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Retrieve simplified task execution lifecycle status."""
    from backend.app.services.project_service import ProjectService
    ProjectService.task_scope(task_id, user.user_id)
    task = TaskService.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    
    if user.role != UserRole.ADMIN and getattr(task, "user_id", None) not in (None, user.user_id):
        raise HTTPException(status_code=403, detail="Unauthorized access to private task")

    status_str = task.status.value if hasattr(task.status, "value") else str(task.status)
    return {
        "task_id": task_id,
        "status": status_str,
        "is_active": status_str in ("PENDING", "RUNNING", "PLANNING", "EXECUTING", "REVIEWING", "WAITING_APPROVAL"),
        "is_completed": status_str in ("COMPLETED", "SUCCESS"),
        "is_failed": status_str in ("FAILED", "ERROR", "CANCELLED"),
        "created_at": task.created_at,
        "completed_at": task.completed_at,
    }


@tasks_v1.get("/{task_id}/result")
def get_task_result(task_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Get final structured result summary of a task."""
    from backend.app.services.project_service import ProjectService
    ProjectService.task_scope(task_id, user.user_id)
    task = TaskService.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
        
    if user.role != UserRole.ADMIN and getattr(task, "user_id", None) not in (None, user.user_id):
        raise HTTPException(status_code=403, detail="Unauthorized access to private task")

    status_str = task.status.value if hasattr(task.status, "value") else str(task.status)
    return {
        "task_id": task_id,
        "status": status_str,
        "summary": task.final_response,
        "error": task.error,
        "completed_at": task.completed_at,
    }


@tasks_v1.get("/{task_id}/events")
def get_task_events(
    task_id: str,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: AuthenticatedUser = Depends(get_current_user),
) -> List[Dict[str, Any]]:
    """Get chronological append-only events for a task."""
    from backend.app.services.project_service import ProjectService
    ProjectService.task_scope(task_id, user.user_id)
    task = TaskService.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
        
    if user.role != UserRole.ADMIN and getattr(task, "user_id", None) not in (None, user.user_id):
        raise HTTPException(status_code=403, detail="Unauthorized access to private task")

    return EventService.list_events(task_id=task_id, limit=limit, offset=offset)


@tasks_v1.get("/{task_id}/implementation-report")
def get_implementation_report(task_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    from backend.app.services.implementation_report import build_implementation_report
    return build_implementation_report(task_id, user.user_id)


@tasks_v1.post("/{task_id}/cancel")
def cancel_task(task_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Execute two-phase task cancellation with ownership verification."""
    from backend.app.services.project_service import ProjectService
    ProjectService.task_scope(task_id, user.user_id)
    task = TaskService.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
        
    if user.role != UserRole.ADMIN and getattr(task, "user_id", None) not in (None, user.user_id):
        raise HTTPException(status_code=403, detail="Unauthorized access to private task")

    from backend.app.services.task_runtime import TaskRuntime
    success = TaskRuntime.cancel_task(task_id, user_id=user.user_id)
    if not success:
        raise HTTPException(status_code=400, detail="Task cannot be cancelled from its current status")
        
    return {"task_id": task_id, "status": "CANCELLED"}


@tasks_v1.post("/{task_id}/pause")
def pause_task(task_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Gracefully pause an executing task."""
    from backend.app.services.project_service import ProjectService
    ProjectService.task_scope(task_id, user.user_id)
    task = TaskService.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
        
    if user.role != UserRole.ADMIN and getattr(task, "user_id", None) not in (None, user.user_id):
        raise HTTPException(status_code=403, detail="Unauthorized access to private task")

    from backend.app.services.task_runtime import TaskRuntime
    success = TaskRuntime.pause_task(task_id, user_id=user.user_id)
    if not success:
        raise HTTPException(status_code=400, detail=f"Task '{task_id}' cannot be paused from status '{task.status}'.")

    return {"task_id": task_id, "status": "PAUSED"}


@tasks_v1.post("/{task_id}/resume-model")
def resume_task_model(task_id: str, user: AuthenticatedUser = Depends(require_role(UserRole.USER))):
    from backend.app.services.multi_agent_service import MultiAgentService
    from backend.app.services.local_model_settings import model_preference, local_models
    from backend.app.services.cloud_model_pool import AUTO
    from backend.app.services.project_service import ProjectService
    ProjectService.task_scope(task_id, user.user_id)
    task = TaskService.get_task(task_id)
    if not task:
        raise HTTPException(404, 'Task not found')
    if (task.metadata or {}).get('model_owner') != user.user_id and user.role != UserRole.ADMIN:
        raise HTTPException(403, 'Task belongs to another user')
    if task.status != TaskStatus.PAUSED:
        raise HTTPException(409, 'Task is not paused')
    selection = model_preference(user.user_id)
    if selection != AUTO and not any(m['name'] == selection and m['selectable'] for m in local_models(user.user_id)['models']):
        raise HTTPException(409, 'Select a verified available local model')
    try:
        return MultiAgentService.resume_capacity(task_id, selection).model_dump(mode='json')
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@tasks_v1.post("/{task_id}/resume")
def resume_task(task_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Resume a paused or interrupted task from durable checkpoint."""
    from backend.app.services.project_service import ProjectService
    ProjectService.task_scope(task_id, user.user_id)
    task = TaskService.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
        
    if user.role != UserRole.ADMIN and getattr(task, "user_id", None) not in (None, user.user_id):
        raise HTTPException(status_code=403, detail="Unauthorized access to private task")

    if task.status == TaskStatus.PAUSED:
        from backend.app.services.multi_agent_service import get_multi_agent_graph
        snapshot = get_multi_agent_graph().get_state({'configurable': {'thread_id': task_id}})
        if any(isinstance(i.value, dict) and i.value.get('kind') == 'cloud_capacity'
               for t in (snapshot.tasks or ()) for i in getattr(t, 'interrupts', ())):
            raise HTTPException(status_code=409, detail='Select a model and use resume-model to resume cloud capacity recovery')
    from backend.app.services.task_runtime import TaskRuntime
    try:
        res = TaskRuntime.resume_task(task_id, user_id=user.user_id)
        return {"task_id": task_id, "status": res.status.value if hasattr(res.status, "value") else str(res.status)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@tasks_v1.get("/{task_id}/artifacts")
def get_task_artifacts(task_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> List[Dict[str, Any]]:
    """List immutable artifacts generated for a task with read-time integrity checks."""
    from backend.app.services.project_service import ProjectService
    ProjectService.task_scope(task_id, user.user_id)
    task = TaskService.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

    from backend.app.services.artifact_service import ArtifactService
    artifacts = ArtifactService.list_by_task(task_id)
    return [a.model_dump() for a in artifacts]


@tasks_v1.get("/{task_id}/context")
def get_task_context(task_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Inspect bounded context bundle and explanation assembled for this task."""
    from backend.app.services.project_service import ProjectService
    ProjectService.task_scope(task_id, user.user_id)
    task = TaskService.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")

    from backend.app.services.context_engine import ContextEngine
    engine = ContextEngine()
    bundle = engine.assemble_context(
        task_id=task_id,
        instruction=task.user_request,
        target_agent=AgentType.SUPERVISOR,
    )
    return bundle.model_dump()


@tasks_v1.get("/{task_id}/trace")
def get_task_trace(task_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Retrieve full hierarchical execution trace for developer telemetry."""
    from backend.app.services.trace_service import TraceService
    trace = TraceService.build_trace(task_id)
    if not trace:
        raise HTTPException(status_code=404, detail=f"Trace for task '{task_id}' not found")
    return trace.model_dump()


@tasks_v1.get("/{task_id}/worker")
def get_task_worker_v1(
    task_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    """Get current distributed worker lease and fencing token for a task."""
    from backend.app.services.task_lease import TaskLeaseService
    from backend.app.services.task_queue import TaskQueue

    lease = TaskLeaseService.get_active_lease(task_id)
    queue_entry = TaskQueue.get_entry(task_id)

    if not lease and not queue_entry:
        raise HTTPException(status_code=404, detail=f"No worker lease or queue record found for task '{task_id}'")

    return {
        "task_id": task_id,
        "lease": lease,
        "assigned_worker_id": queue_entry.assigned_worker_id if queue_entry else (lease.get("worker_id") if lease else None),
        "fencing_token": lease.get("fencing_token") if lease else (queue_entry.current_fencing_token if queue_entry else 0),
        "queue_status": queue_entry.status if queue_entry else None,
    }
