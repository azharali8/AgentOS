import hashlib
import json
from typing import Dict, Any, Optional, List
from datetime import datetime, timezone
import uuid

from backend.app.models.approval import ApprovalRequest, ApprovalStatus
from backend.app.db.database import get_db_session
from backend.app.db.models import ApprovalModel
from backend.app.db.repositories.approval_repository import ApprovalRepository

class ApprovalManager:

    @staticmethod
    def _compute_hash(task_id: str, step_id: str, tool_name: str, operation: str, arguments: Dict[str, Any]) -> str:
        # Sort keys to ensure deterministic hashing
        args_str = json.dumps(arguments, sort_keys=True)
        raw = f"{task_id}:{step_id}:{tool_name}:{operation}:{args_str}"
        return hashlib.sha256(raw.encode('utf-8')).hexdigest()

    @classmethod
    def request_approval(cls, request: ApprovalRequest) -> str:
        # compute deterministic hash for integrity verification
        arg_hash = cls._compute_hash(
            request.task_id, 
            request.step_id, 
            request.tool_name, 
            request.operation, 
            request.arguments_summary
        )
        
        with get_db_session() as session:
            repo = ApprovalRepository(session)
            # Idempotency: if an approval with this ID already exists (e.g., due to
            # LangGraph node replay on resume), skip the insert and return existing ID.
            existing = repo.get_by_id(request.approval_id)
            if existing is not None:
                return request.approval_id
            model = ApprovalModel(
                approval_id=request.approval_id,
                task_id=request.task_id,
                step_id=request.step_id,
                tool_name=request.tool_name,
                operation=request.operation,
                arguments_hash=arg_hash,
                arguments_summary=request.arguments_summary,
                risk_level=request.risk_level.value,
                status=ApprovalStatus.PENDING.value,
                resolution_reason=request.reason,
            )
            repo.create(model)
        
        return request.approval_id
        
    @classmethod
    def get_approval(cls, approval_id: str) -> Optional[ApprovalRequest]:
        with get_db_session() as session:
            repo = ApprovalRepository(session)
            model = repo.get_by_id(approval_id)
            if not model:
                return None
                
            from backend.app.models.tool import RiskLevel
            return ApprovalRequest(
                approval_id=model.approval_id,
                task_id=model.task_id,
                step_id=model.step_id,
                tool_name=model.tool_name,
                operation=model.operation,
                arguments_hash=model.arguments_hash,
                arguments_summary=model.arguments_summary,
                risk_level=RiskLevel(model.risk_level),
                reason=model.resolution_reason or "",
                status=ApprovalStatus(model.status),
                created_at=model.created_at.replace(tzinfo=timezone.utc),
                resolved_at=model.resolved_at.replace(tzinfo=timezone.utc) if model.resolved_at else None,
                resolved_by=model.resolved_by
            )

    @classmethod
    def resolve_approval(
        cls,
        approval_id: str,
        status: ApprovalStatus,
        reason: str = "",
        resolved_by: str = "system",
        task_id: Optional[str] = None,
    ) -> bool:
        if status not in (ApprovalStatus.APPROVED, ApprovalStatus.REJECTED):
            raise ValueError(f"Invalid approval resolution status: {status}")
        with get_db_session() as session:
            query = session.query(ApprovalModel).filter(
                ApprovalModel.approval_id == approval_id,
                ApprovalModel.status == ApprovalStatus.PENDING.value,
            )
            if task_id is not None:
                query = query.filter(ApprovalModel.task_id == task_id)
            updated = query.update(
                {
                    ApprovalModel.status: status.value,
                    ApprovalModel.resolution_reason: reason,
                    ApprovalModel.resolved_at: datetime.now(timezone.utc),
                    ApprovalModel.resolved_by: resolved_by,
                },
                synchronize_session=False,
            )
            session.commit()
            return updated == 1

    @classmethod
    def get_pending_approvals_for_task(cls, task_id: str) -> List[ApprovalRequest]:
        with get_db_session() as session:
            models = (
                session.query(ApprovalModel)
                .filter(
                    ApprovalModel.task_id == task_id,
                    ApprovalModel.status == ApprovalStatus.PENDING.value,
                )
                .all()
            )
            from backend.app.models.tool import RiskLevel
            return [
                ApprovalRequest(
                    approval_id=model.approval_id,
                    task_id=model.task_id,
                    step_id=model.step_id,
                    tool_name=model.tool_name,
                    operation=model.operation,
                    arguments_hash=model.arguments_hash,
                    arguments_summary=model.arguments_summary,
                    risk_level=RiskLevel(model.risk_level),
                    reason=model.resolution_reason or "",
                    status=ApprovalStatus(model.status),
                    created_at=model.created_at.replace(tzinfo=timezone.utc),
                    resolved_at=model.resolved_at.replace(tzinfo=timezone.utc) if model.resolved_at else None,
                    resolved_by=model.resolved_by,
                )
                for model in models
            ]

    @classmethod
    def claim_or_verify_for_task(
        cls,
        task_id: str,
        approved: bool,
        approval_id: Optional[str] = None,
        resolved_by: str = "system",
        reason: str = "",
        already_resolved: bool = False,
    ) -> str:
        """Atomically resolve a task's approval, or verify an already-resolved decision."""
        expected_status = ApprovalStatus.APPROVED if approved else ApprovalStatus.REJECTED
        if already_resolved:
            if not approval_id:
                raise ValueError("approval_id is required when already_resolved=True.")
            record = cls.get_approval(approval_id)
            if record is None or record.task_id != task_id:
                raise ValueError(f"Approval '{approval_id}' is missing or belongs to another task.")
            if record.status != expected_status:
                raise ValueError(
                    f"Approval '{approval_id}' status '{record.status.value}' does not match expected '{expected_status.value}'."
                )
            return approval_id

        if approval_id is not None:
            target_id = approval_id
        else:
            pending = cls.get_pending_approvals_for_task(task_id)
            if len(pending) > 1:
                raise ValueError(f"Multiple pending approvals exist for task '{task_id}'; approval_id is required.")
            if not pending:
                raise ValueError(f"No pending approval found for task '{task_id}'.")
            target_id = pending[0].approval_id

        if not cls.resolve_approval(
            approval_id=target_id,
            status=expected_status,
            reason=reason,
            resolved_by=resolved_by,
            task_id=task_id,
        ):
            raise ValueError(f"Approval '{target_id}' is missing, belongs to another task, or is already resolved.")
        return target_id
        
    @classmethod
    def verify_request(cls, approval_id: str, task_id: str, step_id: str, tool_name: str, operation: str, arguments: Dict[str, Any]) -> bool:
        """Verify the resumed request matches the originally approved request."""
        model = cls.get_approval(approval_id)
        if not model:
            return False
            
        expected_hash = cls._compute_hash(task_id, step_id, tool_name, operation, arguments)
        
        return (
            model.task_id == task_id and
            model.step_id == step_id and
            model.arguments_hash == expected_hash
        )

    @classmethod
    def list_approvals(cls, limit: int = 20, offset: int = 0) -> List[ApprovalRequest]:
        with get_db_session() as session:
            repo = ApprovalRepository(session)
            models = repo.list_approvals(limit, offset)
            from backend.app.models.tool import RiskLevel
            
            res = []
            for model in models:
                res.append(ApprovalRequest(
                    approval_id=model.approval_id,
                    task_id=model.task_id,
                    step_id=model.step_id,
                    tool_name=model.tool_name,
                    operation=model.operation,
                    arguments_hash=model.arguments_hash,
                    arguments_summary=model.arguments_summary,
                    risk_level=RiskLevel(model.risk_level),
                    reason=model.resolution_reason or "",
                    status=ApprovalStatus(model.status),
                    created_at=model.created_at.replace(tzinfo=timezone.utc),
                    resolved_at=model.resolved_at.replace(tzinfo=timezone.utc) if model.resolved_at else None,
                    resolved_by=model.resolved_by
                ))
            return res
