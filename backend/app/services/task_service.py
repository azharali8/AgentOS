from __future__ import annotations
import uuid
import datetime
from typing import Any, Dict, Optional, List
from sqlalchemy.exc import IntegrityError

from backend.app.models.task import TaskRequest, TaskResult, TaskStatus
from backend.app.db.database import get_db_session
from backend.app.db.models import TaskModel
from backend.app.db.repositories.task_repository import TaskRepository

# Deliberate application-level limit to keep indexed values comfortably below
# PostgreSQL's B-tree index entry size limit (~2,704 bytes on an 8 KiB page).
MAX_IDEMPOTENCY_KEY_BYTES = 512


class TaskService:
    @staticmethod
    def validate_idempotency_key(idempotency_key: Optional[str]) -> Optional[str]:
        """Validate and preserve exact idempotency key semantics.

        Returns ``None`` for ``None`` or ``""``. Non-empty strings (including
        whitespace-only keys) are preserved verbatim and must fit within
        ``MAX_IDEMPOTENCY_KEY_BYTES`` UTF-8 bytes.
        """
        if not idempotency_key:
            return None
        if len(idempotency_key.encode("utf-8")) > MAX_IDEMPOTENCY_KEY_BYTES:
            raise ValueError(
                f"Idempotency key must not exceed {MAX_IDEMPOTENCY_KEY_BYTES} UTF-8 bytes"
            )
        return idempotency_key
    @classmethod
    def _to_result(cls, task_model: TaskModel) -> TaskResult:
        return TaskResult(
            task_id=task_model.task_id,
            user_request=task_model.user_request,
            status=TaskStatus(task_model.status),
            created_at=task_model.created_at,
            started_at=task_model.started_at,
            completed_at=task_model.completed_at,
            current_step=task_model.current_step,
            total_steps=task_model.total_steps,
            retry_count=task_model.retry_count,
            replan_count=task_model.replan_count,
            final_response=task_model.final_response,
            error=task_model.error,
            thread_id=task_model.thread_id,
            approval_id=None, # Will be set separately if needed, or we can fetch the pending approval
            metadata=task_model.task_metadata,
        )

    @classmethod
    def _find_by_idempotency_key(cls, session, key: str) -> Optional[TaskModel]:
        existing = session.query(TaskModel).filter_by(idempotency_key=key).first()
        if existing is not None:
            return existing
        # Transition fallback for metadata-only rows created before Stage 2 backfill.
        all_tasks = session.query(TaskModel).filter(
            TaskModel.idempotency_key.is_(None),
            TaskModel.task_metadata.is_not(None),
        ).all()
        return next(
            (t for t in all_tasks if (t.task_metadata or {}).get("idempotency_key") == key),
            None,
        )

    @classmethod
    def create_task_with_status(
        cls,
        request: TaskRequest,
        idempotency_key: Optional[str] = None,
    ) -> tuple[TaskResult, bool]:
        """Create a task or return an existing idempotent match.

        Returns ``(task_result, created)`` where ``created`` is ``True`` only
        when this invocation inserted the new ``TaskModel`` row.

        Empty strings and ``None`` are stored as SQL ``NULL`` (multiple NULLs
        are distinct in both SQLite and PostgreSQL unique indexes). Non-empty
        keys, including whitespace-only strings, are preserved verbatim.
        """
        task_id = str(uuid.uuid4())
        key = cls.validate_idempotency_key(idempotency_key)

        with get_db_session() as session:
            if key:
                existing = cls._find_by_idempotency_key(session, key)
                if existing:
                    if existing.user_request != request.instruction:
                        raise ValueError("Idempotency key mismatch with different request")
                    return cls._to_result(existing), False

            task_model = TaskModel(
                task_id=task_id,
                user_request=request.instruction,
                status=TaskStatus.PENDING.value,
                thread_id=task_id, # LangGraph thread_id
                idempotency_key=key,
                task_metadata={"idempotency_key": key} if key else {},
            )
            try:
                session.add(task_model)
                session.commit()
                session.refresh(task_model)
                return cls._to_result(task_model), True
            except IntegrityError:
                session.rollback()
                if not key:
                    raise
                existing = session.query(TaskModel).filter_by(idempotency_key=key).first()
                if existing is None:
                    raise
                if existing.user_request != request.instruction:
                    raise ValueError("Idempotency key mismatch with different request")
                return cls._to_result(existing), False

    @classmethod
    def create_task(cls, request: TaskRequest, idempotency_key: Optional[str] = None) -> TaskResult:
        task, _ = cls.create_task_with_status(request, idempotency_key=idempotency_key)
        return task

    @classmethod
    def get_task(cls, task_id: str) -> Optional[TaskResult]:
        with get_db_session() as session:
            repo = TaskRepository(session)
            task = repo.get_by_id(task_id)
            if not task:
                return None
            result = cls._to_result(task)
            # Find pending approval if WAITING_APPROVAL
            if result.status == TaskStatus.WAITING_APPROVAL:
                from backend.app.db.models import ApprovalModel
                pending_app = session.query(ApprovalModel).filter(
                    ApprovalModel.task_id == task_id,
                    ApprovalModel.status == "PENDING"
                ).first()
                if pending_app:
                    result.approval_id = pending_app.approval_id
            return result

    TERMINAL_STATUSES = (
        TaskStatus.COMPLETED.value,
        TaskStatus.FAILED.value,
        TaskStatus.CANCELLED.value,
    )

    @classmethod
    def _fencing_filters(cls, task_id: str, fencing_token: Optional[int], worker_id: Optional[str]) -> Optional[list]:
        if fencing_token is None and worker_id is None:
            return []
        if (
            fencing_token is None
            or not worker_id
            or not isinstance(fencing_token, int)
            or isinstance(fencing_token, bool)
            or fencing_token <= 0
        ):
            return None
        from sqlalchemy import exists
        from backend.app.db.models import QueueEntryModel
        from backend.app.services.task_lease import TaskLeaseService
        return [
            exists().where(
                QueueEntryModel.task_id == task_id,
                QueueEntryModel.current_fencing_token == fencing_token,
            ),
            TaskLeaseService.active_lease_exists_clause(task_id, fencing_token, worker_id=worker_id),
        ]

    @classmethod
    def update_task_status(
        cls,
        task_id: str,
        status: TaskStatus,
        fencing_token: Optional[int] = None,
        worker_id: Optional[str] = None,
    ) -> bool:
        fence = cls._fencing_filters(task_id, fencing_token, worker_id)
        if fence is None:
            return False
        with get_db_session() as session:
            updated = (
                session.query(TaskModel)
                .filter(
                    TaskModel.task_id == task_id,
                    ~TaskModel.status.in_(cls.TERMINAL_STATUSES),
                    *fence,
                )
                .update({TaskModel.status: status.value}, synchronize_session=False)
            )
            session.commit()
            return updated == 1

    @classmethod
    def set_pending_approval(cls, task_id: str, approval_id: str) -> None:
        with get_db_session() as session:
            repo = TaskRepository(session)
            task = repo.get_by_id(task_id)
            if task:
                task.status = TaskStatus.WAITING_APPROVAL.value
                repo.update(task)

    @classmethod
    def set_final_response(
        cls,
        task_id: str,
        response: str,
        fencing_token: Optional[int] = None,
        worker_id: Optional[str] = None,
    ) -> bool:
        fence = cls._fencing_filters(task_id, fencing_token, worker_id)
        if fence is None:
            return False
        with get_db_session() as session:
            updated = (
                session.query(TaskModel)
                .filter(
                    TaskModel.task_id == task_id,
                    ~TaskModel.status.in_(cls.TERMINAL_STATUSES),
                    *fence,
                )
                .update(
                    {
                        TaskModel.final_response: response,
                        TaskModel.status: TaskStatus.COMPLETED.value,
                        TaskModel.completed_at: datetime.datetime.now(datetime.timezone.utc),
                    },
                    synchronize_session=False,
                )
            )
            session.commit()
            return updated == 1

    @classmethod
    def set_error(
        cls,
        task_id: str,
        error: str,
        fencing_token: Optional[int] = None,
        worker_id: Optional[str] = None,
    ) -> bool:
        fence = cls._fencing_filters(task_id, fencing_token, worker_id)
        if fence is None:
            return False
        with get_db_session() as session:
            updated = (
                session.query(TaskModel)
                .filter(
                    TaskModel.task_id == task_id,
                    ~TaskModel.status.in_(cls.TERMINAL_STATUSES),
                    *fence,
                )
                .update(
                    {
                        TaskModel.error: error,
                        TaskModel.status: TaskStatus.FAILED.value,
                        TaskModel.completed_at: datetime.datetime.now(datetime.timezone.utc),
                    },
                    synchronize_session=False,
                )
            )
            session.commit()
            return updated == 1

    @classmethod
    def cancel_task(cls, task_id: str) -> bool:
        """Cancel a task. If executing, request termination."""
        with get_db_session() as session:
            repo = TaskRepository(session)
            task = repo.get_by_id(task_id)
            if not task:
                return False
            
            if task.status in [TaskStatus.PENDING.value, TaskStatus.PLANNING.value, TaskStatus.WAITING_APPROVAL.value]:
                task.status = TaskStatus.CANCELLED.value
                task.completed_at = datetime.datetime.now(datetime.timezone.utc)
                repo.update(task)
                return True
            elif task.status in [TaskStatus.EXECUTING.value, TaskStatus.REVIEWING.value]:
                # ExecutionManager handles the actual subprocess cancellation
                from backend.app.services.execution_manager import ExecutionManager
                ExecutionManager.request_cancellation(task_id)
                task.status = TaskStatus.CANCELLED.value
                task.completed_at = datetime.datetime.now(datetime.timezone.utc)
                repo.update(task)
                return True
            return False

    @classmethod
    def list_tasks(cls, limit: int = 20, offset: int = 0) -> List[TaskResult]:
        with get_db_session() as session:
            repo = TaskRepository(session)
            tasks = repo.list_tasks(limit, offset)
            return [cls._to_result(t) for t in tasks]

    _graph_configs: Dict[str, Dict[str, Any]] = {}

    @classmethod
    def get_graph_config(cls, task_id: str) -> Optional[Dict[str, Any]]:
        if task_id in cls._graph_configs:
            return cls._graph_configs[task_id]
        return {"configurable": {"thread_id": task_id}}

    @classmethod
    def store_graph_config(cls, task_id: str, config: Dict[str, Any]) -> None:
        cls._graph_configs[task_id] = config
