from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from datetime import datetime

from backend.app.auth.service import AuthenticatedUser, get_current_user
from backend.app.models.task import TaskResult
from backend.app.services.event_service import EventService
from backend.app.services.task_access_service import TaskAccessService
from backend.app.services.task_service import TaskService

router = APIRouter()


class TaskEventResponse(BaseModel):
    event_id: str
    task_id: str
    event_type: str
    timestamp: datetime
    step_id: Optional[str] = None
    payload: Optional[dict] = None


@router.get("", response_model=List[TaskResult])
def list_tasks(
    limit: int = Query(20, ge=1, le=100, description="Max number of tasks to return"),
    offset: int = Query(0, ge=0, description="Offset from start"),
    user: AuthenticatedUser = Depends(get_current_user),
):
    """List tasks visible to the current user via relational ownership."""
    tasks = TaskService.list_tasks(limit=limit, offset=offset)
    return TaskAccessService.filter_visible_tasks(tasks, user)


@router.get("/{task_id}", response_model=TaskResult)
def get_task(task_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    """Get status and details of a single task."""
    TaskAccessService.require_task_access(task_id, user)
    task = TaskService.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@router.post("/{task_id}/cancel", response_model=dict)
def cancel_task(task_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    """Cancel a running, pending, or waiting task."""
    TaskAccessService.require_task_access(task_id, user)

    success = TaskService.cancel_task(task_id)
    if not success:
        task = TaskService.get_task(task_id)
        raise HTTPException(
            status_code=400,
            detail=f"Task cannot be cancelled from status: {task.status if task else 'unknown'}",
        )
    return {"status": "CANCELLED", "task_id": task_id}


@router.get("/{task_id}/history", response_model=List[TaskEventResponse])
def get_task_history(
    task_id: str,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Get the chronological append-only event timeline for a task."""
    TaskAccessService.require_task_access(task_id, user)
    events = EventService.list_events(task_id, limit=limit, offset=offset)
    return events
