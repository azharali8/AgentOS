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
from backend.app.services.task_access_service import TaskAccessService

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
    return TaskAccessService.filter_visible_approvals(records, user)


@approvals_v1.get("/{approval_id}", response_model=ApprovalRequest)
def get_approval_v1(approval_id: str, user: AuthenticatedUser = Depends(get_current_user)):
    """Get details of an approval request."""
    return TaskAccessService.require_approval_access(approval_id, user)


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
    record = TaskAccessService.require_approval_access(approval_id, user)

    if record.status != ApprovalStatus.PENDING:
        raise HTTPException(
            status_code=409,
            detail=f"Approval already resolved with status: {record.status}",
        )

    # Atomically claim and persist the approval decision before resuming.
    resolution_status = ApprovalStatus.APPROVED if req.approved else ApprovalStatus.REJECTED
    won = ApprovalManager.resolve_approval(
        approval_id,
        resolution_status,
        reason=req.reason or "",
        resolved_by=user.user_id,
        task_id=record.task_id,
    )
    if not won:
        raise HTTPException(
            status_code=409,
            detail="Approval already resolved",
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

    # Resume the multi-agent graph only for the winning resolver.
    MultiAgentService.resume_approval(
        task_id=record.task_id,
        approved=req.approved,
        approval_id=approval_id,
        resolved_by=user.user_id,
        reason=req.reason or "",
        already_resolved=True,
    )

    return {
        "approval_id": approval_id,
        "task_id": record.task_id,
        "status": resolution_status.value,
        "resolved_by": user.user_id,
    }
