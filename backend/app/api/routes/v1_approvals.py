"""AgentOS API v1 — Human-in-the-Loop Approvals routes."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.app.auth.service import AuthenticatedUser, UserRole, get_current_user, require_role
from backend.app.models.approval import ApprovalRequest, ApprovalStatus
from backend.app.security.approval import ApprovalManager
from backend.app.services.event_service import EventService
from backend.app.services.multi_agent_service import MultiAgentService

approvals_v1 = APIRouter(prefix="/approvals", tags=["v1-approvals"])


class ApprovalResolveRequestV1(BaseModel):
    approved: bool = Field(default=True, description="Approve (True) or Reject (False)")
    reason: Optional[str] = None


@approvals_v1.get("", response_model=List[ApprovalRequest])
def list_approvals_v1(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: AuthenticatedUser = Depends(get_current_user),
):
    """List pending and resolved approvals with pagination."""
    records = ApprovalManager.list_approvals(limit=limit, offset=offset)
    from backend.app.services.project_service import ProjectService
    visible = []
    for record in records:
        try:
            ProjectService.task_scope(record.task_id, user.user_id)
            visible.append(record)
        except HTTPException:
            continue
    return visible


@approvals_v1.get("/{approval_id}", response_model=ApprovalRequest)
def get_approval_v1(approval_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    """Get details of an approval request."""
    record = ApprovalManager.get_approval(approval_id)
    if record:
        from backend.app.services.project_service import ProjectService
        ProjectService.task_scope(record.task_id, user.user_id)
    if not record:
        raise HTTPException(status_code=404, detail=f"Approval '{approval_id}' not found")
    return record


@approvals_v1.post("/{approval_id}/resolve")
def resolve_approval_v1(
    approval_id: str,
    req: ApprovalResolveRequestV1,
    user: AuthenticatedUser = Depends(require_role(UserRole.DEVELOPER)),
) -> Dict[str, Any]:
    """
    Authoritatively resolve a pending human approval and resume the LangGraph execution.
    Requires DEVELOPER or ADMIN role.
    """
    record = ApprovalManager.get_approval(approval_id)
    if record:
        from backend.app.services.project_service import ProjectService
        ProjectService.task_scope(record.task_id, user.user_id)
    if not record:
        raise HTTPException(status_code=404, detail=f"Approval '{approval_id}' not found")

    if record.status != ApprovalStatus.PENDING:
        raise HTTPException(
            status_code=409,
            detail=f"Approval already resolved with status: {record.status}",
        )

    # Resolve approval in ApprovalManager
    resolution_status = ApprovalStatus.APPROVED if req.approved else ApprovalStatus.REJECTED
    ApprovalManager.resolve_approval(approval_id, resolution_status, resolved_by=user.user_id)

    # Resume the multi-agent graph
    MultiAgentService.resume_approval(
        task_id=record.task_id,
        approved=req.approved,
    )

    EventService.record_event(
        task_id=record.task_id,
        event_type="APPROVAL_RESOLVED",
        payload={
            "approval_id": approval_id,
            "approved": req.approved,
            "resolved_by": user.user_id,
            "reason": req.reason,
        }
    )

    return {
        "approval_id": approval_id,
        "task_id": record.task_id,
        "status": resolution_status.value,
        "resolved_by": user.user_id,
    }
