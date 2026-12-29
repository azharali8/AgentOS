"""Centralized, fail-closed task existence, scope, and resource ownership enforcement.

Ownership is resolved strictly from the relational chain:
    ConversationTaskModel -> ConversationModel -> ProjectModel.owner_id

TaskAccessService deliberately does NOT enforce operation-specific roles (such
as DEVELOPER for approval resolution); routes keep role authorization at the
HTTP boundary while delegating existence/scope/ownership here.
"""

from __future__ import annotations

from typing import Dict, List, Sequence, Tuple

from fastapi import HTTPException

from backend.app.auth.service import AuthenticatedUser, UserRole
from backend.app.config.settings import settings
from backend.app.db.database import get_db_session
from backend.app.db.models import (
    ConversationModel,
    ConversationTaskModel,
    ProjectModel,
    TaskModel,
)
from backend.app.models.approval import ApprovalRequest
from backend.app.models.task import TaskResult
from backend.app.security.approval import ApprovalManager


class TaskAccessService:
    """Single fail-closed seam for task access checks and relational filtering."""

    @staticmethod
    def _can_access_unscoped(user: AuthenticatedUser) -> bool:
        """Unscoped tasks are ADMIN-only when auth is enabled; allowed in single-user dev mode."""
        return user.role == UserRole.ADMIN or not settings.AUTH_ENABLED

    @staticmethod
    def _load_scopes_by_task_id(
        db,
        task_ids: Sequence[str],
    ) -> Dict[str, Tuple[str, Dict[str, str]]]:
        """Batch-resolve task_id -> (owner_id, scope_dict) via relational joins."""
        unique_ids = list({tid for tid in task_ids if tid})
        if not unique_ids:
            return {}
        rows = (
            db.query(ConversationTaskModel.task_id, ProjectModel, ConversationModel)
            .join(
                ConversationModel,
                ConversationModel.conversation_id == ConversationTaskModel.conversation_id,
            )
            .join(
                ProjectModel,
                ProjectModel.project_id == ConversationModel.project_id,
            )
            .filter(ConversationTaskModel.task_id.in_(unique_ids))
            .all()
        )
        return {
            task_id: (
                project.owner_id,
                {
                    "project_id": project.project_id,
                    "conversation_id": conversation.conversation_id,
                    "workspace_path": project.workspace_path,
                },
            )
            for task_id, project, conversation in rows
        }

    @classmethod
    def require_task_access(cls, task_id: str, user: AuthenticatedUser) -> Dict[str, str]:
        """Verify task existence and caller ownership.

        - Missing task -> 404 (for every role, including ADMIN).
        - Project-scoped task owned by another user -> 404.
        - Existing unscoped task -> {} for ADMIN, 404 for non-ADMIN.
        - Owned project-scoped task -> {project_id, conversation_id, workspace_path}.
        """
        with get_db_session() as db:
            exists = (
                db.query(TaskModel.task_id)
                .filter(TaskModel.task_id == task_id)
                .first()
            )
            if exists is None:
                raise HTTPException(status_code=404, detail="Task not found")
            scopes = cls._load_scopes_by_task_id(db, [task_id])
            entry = scopes.get(task_id)
            if entry is None:
                if cls._can_access_unscoped(user):
                    return {}
                raise HTTPException(status_code=404, detail="Task not found")
            owner_id, scope = entry
            if owner_id != user.user_id:
                raise HTTPException(status_code=404, detail="Task not found")
            return scope

    @classmethod
    def require_approval_access(cls, approval_id: str, user: AuthenticatedUser) -> ApprovalRequest:
        """Load an approval record and verify access to its associated task."""
        record = ApprovalManager.get_approval(approval_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Approval '{approval_id}' not found")
        try:
            cls.require_task_access(record.task_id, user)
        except HTTPException:
            raise HTTPException(status_code=404, detail=f"Approval '{approval_id}' not found")
        return record

    @classmethod
    def filter_visible_tasks(
        cls,
        tasks: Sequence[TaskResult],
        user: AuthenticatedUser,
    ) -> List[TaskResult]:
        """Filter tasks using relational ownership (never metadata fallback)."""
        if not tasks:
            return []
        with get_db_session() as db:
            scopes = cls._load_scopes_by_task_id(db, [t.task_id for t in tasks])
        visible: List[TaskResult] = []
        for task in tasks:
            entry = scopes.get(task.task_id)
            if entry is None:
                if cls._can_access_unscoped(user):
                    visible.append(task)
                continue
            owner_id, _ = entry
            if owner_id == user.user_id:
                visible.append(task)
        return visible

    @classmethod
    def filter_visible_approvals(
        cls,
        approvals: Sequence[ApprovalRequest],
        user: AuthenticatedUser,
    ) -> List[ApprovalRequest]:
        """Filter approvals using the same relational ownership rule in one batch query."""
        if not approvals:
            return []
        with get_db_session() as db:
            scopes = cls._load_scopes_by_task_id(db, [a.task_id for a in approvals])
        visible: List[ApprovalRequest] = []
        for approval in approvals:
            entry = scopes.get(approval.task_id)
            if entry is None:
                if cls._can_access_unscoped(user):
                    visible.append(approval)
                continue
            owner_id, _ = entry
            if owner_id == user.user_id:
                visible.append(approval)
        return visible
