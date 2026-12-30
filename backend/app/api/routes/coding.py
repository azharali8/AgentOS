"""
AgentOS Phase 4 — REST API endpoints for the Autonomous Coding Workflow.
"""

from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.app.auth.service import AuthenticatedUser, UserRole, get_current_user, require_role
from backend.app.models.task import TaskResult
from backend.app.security.rate_limit import RateLimiter
from backend.app.services.coding_service import CodingService
from backend.app.services.project_service import ProjectService
from backend.app.services.task_access_service import TaskAccessService

router = APIRouter(prefix="/coding", tags=["coding"])


class CodingTaskRequest(BaseModel):
    instruction: str = Field(..., min_length=3, description="Software engineering or debugging instruction.")
    sync: bool = Field(default=False, description="Run synchronously for testing/scripts.")
    project_id: Optional[str] = Field(default=None, description="Target project ID owned by the authenticated user.")


class CodingApprovalResolution(BaseModel):
    approved: bool = Field(default=True, description="Approve or reject proposed code patch.")
    approval_id: Optional[str] = Field(default=None, description="Specific pending approval ID when multiple exist.")


@router.post("/run", response_model=TaskResult)
def run_coding_task(
    req: CodingTaskRequest,
    user: AuthenticatedUser = Depends(require_role(UserRole.USER)),
) -> TaskResult:
    """Start an autonomous software engineering and debugging task."""
    RateLimiter.check_rate_limit(f"coding_run:{user.user_id}")
    target_project_id = req.project_id or ProjectService.list(user.user_id).get("active_project_id")
    if not target_project_id:
        raise HTTPException(
            status_code=409,
            detail="Select or connect an active project before starting a coding task.",
        )
    ProjectService.validate_submission(target_project_id, None, user.user_id)
    return CodingService.start_coding_task(
        instruction=req.instruction,
        sync=req.sync,
        project_id=target_project_id,
        owner_id=user.user_id,
    )


@router.get("/{task_id}")
def get_coding_status(
    task_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    """Get current status and phase of a coding workflow task."""
    TaskAccessService.require_task_access(task_id, user)
    state = CodingService.get_coding_state(task_id)
    if not state:
        raise HTTPException(status_code=404, detail="Coding task not found")
    return {
        "task_id": task_id,
        "status": state.get("status", "UNKNOWN"),
        "iteration": state.get("iteration", 0),
        "approval_id": state.get("approval_id"),
        "approval_status": state.get("approval_status"),
        "patch_hash": state.get("patch_hash"),
    }


@router.get("/{task_id}/diagnosis")
def get_coding_diagnosis(
    task_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    """Get the root-cause diagnosis formulated by the DebuggerAgent."""
    TaskAccessService.require_task_access(task_id, user)
    diag = CodingService.get_diagnosis(task_id)
    if not diag:
        raise HTTPException(status_code=404, detail="Diagnosis not available for this task")
    return diag


@router.get("/{task_id}/report")
def get_coding_report(
    task_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    """Get the final engineering report for a completed coding task."""
    TaskAccessService.require_task_access(task_id, user)
    report = CodingService.get_final_report(task_id)
    if not report:
        raise HTTPException(status_code=404, detail="Report not available for this task")
    return report


@router.post("/{task_id}/resolve", response_model=TaskResult)
def resolve_coding_approval(
    task_id: str,
    resolution: CodingApprovalResolution,
    user: AuthenticatedUser = Depends(require_role(UserRole.DEVELOPER)),
) -> TaskResult:
    """Resolve human approval and resume the autonomous coding workflow."""
    TaskAccessService.require_task_access(task_id, user)
    try:
        result = CodingService.resume_approval(
            task_id=task_id,
            approved=resolution.approved,
            approval_id=resolution.approval_id,
            resolved_by=user.user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not result:
        raise HTTPException(status_code=404, detail="Task not found")
    return result
