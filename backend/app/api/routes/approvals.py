from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from backend.app.auth.service import AuthenticatedUser, UserRole, get_current_user, require_role
from backend.app.models.approval import ApprovalRequest, ApprovalResponse, ApprovalStatus
from backend.app.models.task import TaskResult
from backend.app.security.approval import ApprovalManager
from backend.app.services.agent_service import AgentService
from backend.app.services.project_service import ProjectService

router = APIRouter()


def _require_approval_access(approval_id: str, user: AuthenticatedUser) -> ApprovalRequest:
    """Resolve an approval record and enforce task ownership."""
    record = ApprovalManager.get_approval(approval_id)
    if not record:
        raise HTTPException(status_code=404, detail="Approval not found")
    scope = ProjectService.task_scope(record.task_id, user.user_id)
    if not scope and user.role != UserRole.ADMIN:
        raise HTTPException(status_code=404, detail="Approval not found")
    return record


class ApprovalResolution(BaseModel):
    status: ApprovalStatus
    reason: Optional[str] = None


@router.get("", response_model=List[ApprovalRequest])
def list_approvals(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: AuthenticatedUser = Depends(get_current_user),
):
    """List pending and resolved approvals within the caller's permitted scope."""
    records = ApprovalManager.list_approvals(limit=limit, offset=offset)
    visible: List[ApprovalRequest] = []
    for record in records:
        try:
            scope = ProjectService.task_scope(record.task_id, user.user_id)
        except HTTPException:
            continue
        if not scope and user.role != UserRole.ADMIN:
            continue
        visible.append(record)
    return visible


@router.get("/{approval_id}", response_model=ApprovalRequest)
def get_approval(approval_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    """Get details of an approval request."""
    return _require_approval_access(approval_id, user)


@router.post("/{approval_id}/resolve", response_model=TaskResult)
def resolve_approval(
    approval_id: str,
    resolution: ApprovalResolution,
    user: AuthenticatedUser = Depends(require_role(UserRole.DEVELOPER)),
):
    """
    Resolve a pending approval (APPROVED or REJECTED) and resume the agent graph.
    Requires DEVELOPER or ADMIN role and task ownership.
    """
    record = _require_approval_access(approval_id, user)

    if record.status != ApprovalStatus.PENDING:
        raise HTTPException(
            status_code=409,
            detail=f"Approval already resolved with status: {record.status}",
        )

    approved = resolution.status == ApprovalStatus.APPROVED
    task_id = record.task_id

    result = AgentService.resolve_approval(
        task_id=task_id,
        approval_id=approval_id,
        approved=approved,
    )
    if not result:
        raise HTTPException(status_code=404, detail="Task not found")

    return result
