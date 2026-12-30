"""
AgentOS Phase 15 — Distributed Task Leasing.
"""


from __future__ import annotations

import datetime
import logging
import uuid
from typing import Any, Dict, List, Optional
from pydantic import BaseModel
from sqlalchemy import exists
from sqlalchemy.exc import IntegrityError

from backend.app.db.database import get_db_session
from backend.app.db.models import QueueEntryModel, TaskLeaseModel, TaskModel
from backend.app.services.database_health import with_db_retry
from backend.app.services.event_service import EventService

logger = logging.getLogger("agentos.task_lease")


class LeaseStatus:
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"
    RELEASED = "RELEASED"
    REVOKED = "REVOKED"


class FencingTokenMismatchError(Exception):
    """Raised when a worker attempts an operation with a stale fencing token."""
    pass


class LeaseAcquisitionError(Exception):
    """Raised when a task lease cannot be acquired."""
    pass


class TaskLeaseDTO(BaseModel):
    lease_id: str
    task_id: str
    worker_id: str
    fencing_token: int
    lease_started_at: Optional[datetime.datetime] = None
    lease_expires_at: Optional[datetime.datetime] = None
    last_renewed_at: Optional[datetime.datetime] = None
    status: str
    renew_count: int = 0


def _to_lease_dto(m: TaskLeaseModel) -> TaskLeaseDTO:
    return TaskLeaseDTO(
        lease_id=m.lease_id,
        task_id=m.task_id,
        worker_id=m.worker_id,
        fencing_token=m.fencing_token,
        lease_started_at=m.lease_started_at,
        lease_expires_at=m.lease_expires_at,
        last_renewed_at=m.last_renewed_at,
        status=m.status,
        renew_count=m.renew_count,
    )


class TaskLeaseService:
    """Manages distributed task lease acquisition, renewal, and monotonic fencing tokens."""

    DEFAULT_LEASE_TTL_SECONDS = 30
    _LEASE_CONFLICT_INDEXES = (
        "uq_task_leases_one_active_per_task",
        "uq_task_leases_task_fencing_token",
    )
    _ELIGIBLE_QUEUE_STATUSES = ("QUEUED", "RECOVERY_REQUIRED", "DISPATCHED", "RUNNING")
    _TERMINAL_TASK_STATUSES = ("COMPLETED", "FAILED", "CANCELLED")
    _PAUSED_TASK_STATUSES = ("WAITING_APPROVAL", "PAUSED")

    _SQLITE_LEASE_CONFLICT_MESSAGES = (
        "UNIQUE constraint failed: task_leases.task_id, task_leases.fencing_token",
        "UNIQUE constraint failed: task_leases.task_id",
    )

    @classmethod
    def _is_lease_conflict(cls, exc: IntegrityError) -> bool:
        orig = exc.orig
        diag = getattr(orig, "diag", None)
        constraint_name = getattr(diag, "constraint_name", None)
        if constraint_name is not None:
            return constraint_name in cls._LEASE_CONFLICT_INDEXES
        msg = str(orig or exc)
        if any(name in msg for name in cls._LEASE_CONFLICT_INDEXES):
            return True
        # SQLite reports exact unique column lists; match precisely so PK/other unique errors propagate.
        return any(
            msg == prefix or msg.startswith(prefix + "\n") or msg.endswith(prefix)
            for prefix in cls._SQLITE_LEASE_CONFLICT_MESSAGES
        )

    @classmethod
    def active_lease_exists_clause(
        cls,
        task_id: str,
        fencing_token: int,
        worker_id: Optional[str] = None,
        now: Optional[datetime.datetime] = None,
    ):
        """SQL EXISTS predicate verifying an active, unexpired lease matching token (and worker)."""
        ts = now or datetime.datetime.now(datetime.timezone.utc)
        conds = [
            TaskLeaseModel.task_id == task_id,
            TaskLeaseModel.fencing_token == fencing_token,
            TaskLeaseModel.status == LeaseStatus.ACTIVE,
            TaskLeaseModel.lease_expires_at > ts,
        ]
        if worker_id is not None:
            conds.append(TaskLeaseModel.worker_id == worker_id)
        return exists().where(*conds)

    @classmethod
    @with_db_retry(max_retries=3)
    def acquire_lease(
        cls,
        task_id: str,
        worker_id: str,
        ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
    ) -> TaskLeaseDTO:
        """Atomically acquire or re-acquire a lease for a task, assigning an incremented monotonic fencing token."""
        now = datetime.datetime.now(datetime.timezone.utc)
        expires_at = now + datetime.timedelta(seconds=ttl_seconds)

        with get_db_session() as session:
            # Consistent lock ordering: lock tasks row first (FOR UPDATE on PostgreSQL)
            # before inspecting lease/queue state so terminalization and acquisition serialize.
            task_row = (
                session.query(TaskModel)
                .filter_by(task_id=task_id)
                .with_for_update()
                .first()
            )
            if task_row is not None and task_row.status in cls._TERMINAL_TASK_STATUSES:
                raise LeaseAcquisitionError(
                    f"Task '{task_id}' is already in terminal status '{task_row.status}'."
                )
            if task_row is not None and task_row.status in cls._PAUSED_TASK_STATUSES:
                raise LeaseAcquisitionError(
                    f"Task '{task_id}' is in non-leaseable status '{task_row.status}'."
                )

            existing = (
                session.query(TaskLeaseModel)
                .filter(TaskLeaseModel.task_id == task_id)
                .order_by(TaskLeaseModel.fencing_token.desc())
                .first()
            )
            queue_entry = session.query(QueueEntryModel).filter_by(task_id=task_id).first()

            if queue_entry is not None and queue_entry.status not in cls._ELIGIBLE_QUEUE_STATUSES:
                raise LeaseAcquisitionError(
                    f"Task '{task_id}' queue entry is no longer eligible for lease acquisition (status '{queue_entry.status}')."
                )

            existing_max = existing.fencing_token if existing else 0
            queue_token = queue_entry.current_fencing_token if (queue_entry and queue_entry.current_fencing_token) else 0
            next_fencing_token = max(existing_max, queue_token) + 1

            if existing:
                exp_utc = (
                    existing.lease_expires_at.replace(tzinfo=datetime.timezone.utc)
                    if existing.lease_expires_at.tzinfo is None
                    else existing.lease_expires_at
                )
                is_active = (existing.status == LeaseStatus.ACTIVE) and (exp_utc > now)

                if is_active and existing.worker_id != worker_id:
                    raise LeaseAcquisitionError(
                        f"Task '{task_id}' is already actively leased by worker '{existing.worker_id}' until {exp_utc.isoformat()}."
                    )

                if existing.status == LeaseStatus.ACTIVE:
                    replaced = (
                        session.query(TaskLeaseModel)
                        .filter(
                            TaskLeaseModel.lease_id == existing.lease_id,
                            TaskLeaseModel.status == LeaseStatus.ACTIVE,
                        )
                        .update(
                            {TaskLeaseModel.status: LeaseStatus.REVOKED if is_active else LeaseStatus.EXPIRED},
                            synchronize_session=False,
                        )
                    )
                    if replaced != 1:
                        session.rollback()
                        raise LeaseAcquisitionError(f"Task '{task_id}' lease changed concurrently; retry acquisition.")

            lease_id = f"lease-{uuid.uuid4().hex[:12]}"
            lease = TaskLeaseModel(
                lease_id=lease_id,
                task_id=task_id,
                worker_id=worker_id,
                fencing_token=next_fencing_token,
                lease_started_at=now,
                lease_expires_at=expires_at,
                last_renewed_at=now,
                status=LeaseStatus.ACTIVE,
                renew_count=0,
            )
            session.add(lease)

            if queue_entry is not None:
                updated_q = (
                    session.query(QueueEntryModel)
                    .filter(
                        QueueEntryModel.task_id == task_id,
                        QueueEntryModel.status.in_(cls._ELIGIBLE_QUEUE_STATUSES),
                        QueueEntryModel.current_fencing_token == queue_token,
                        ~exists().where(
                            TaskModel.task_id == task_id,
                            TaskModel.status.in_(cls._TERMINAL_TASK_STATUSES),
                        ),
                    )
                    .update(
                        {
                            QueueEntryModel.assigned_worker_id: worker_id,
                            QueueEntryModel.current_fencing_token: next_fencing_token,
                            QueueEntryModel.status: "RUNNING",
                        },
                        synchronize_session=False,
                    )
                )
                if updated_q != 1:
                    session.rollback()
                    raise LeaseAcquisitionError(
                        f"Task '{task_id}' queue entry is no longer eligible for lease acquisition."
                    )

            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                if cls._is_lease_conflict(exc):
                    raise LeaseAcquisitionError(f"Task '{task_id}' lease acquisition conflicted concurrently.") from exc
                raise

            session.refresh(lease)

            EventService.record_event(
                task_id=task_id,
                event_type="TASK_LEASE_ACQUIRED",
                payload={
                    "lease_id": lease_id,
                    "worker_id": worker_id,
                    "fencing_token": next_fencing_token,
                    "expires_at": expires_at.isoformat(),
                },
            )
            return _to_lease_dto(lease)

    @classmethod
    @with_db_retry(max_retries=3)
    def renew_lease(
        cls,
        lease_id: str,
        worker_id: str,
        fencing_token: int,
        ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
        task_id: Optional[str] = None,
    ) -> TaskLeaseDTO:
        """Atomically renew an active, unexpired lease owned by worker_id with fencing_token."""
        now = datetime.datetime.now(datetime.timezone.utc)
        expires_at = now + datetime.timedelta(seconds=ttl_seconds)

        with get_db_session() as session:
            query = session.query(TaskLeaseModel).filter(
                TaskLeaseModel.lease_id == lease_id,
                TaskLeaseModel.worker_id == worker_id,
                TaskLeaseModel.fencing_token == fencing_token,
                TaskLeaseModel.status == LeaseStatus.ACTIVE,
                TaskLeaseModel.lease_expires_at > now,
            )
            if task_id is not None:
                query = query.filter(TaskLeaseModel.task_id == task_id)
            updated = query.update(
                {
                    TaskLeaseModel.lease_expires_at: expires_at,
                    TaskLeaseModel.last_renewed_at: now,
                    TaskLeaseModel.renew_count: TaskLeaseModel.renew_count + 1,
                },
                synchronize_session=False,
            )
            session.commit()
            if updated != 1:
                lease = session.query(TaskLeaseModel).filter_by(lease_id=lease_id).first()
                if not lease:
                    raise LeaseAcquisitionError(f"Lease '{lease_id}' not found.")
                if lease.worker_id != worker_id:
                    raise LeaseAcquisitionError(f"Worker '{worker_id}' does not own lease '{lease_id}'.")
                if lease.fencing_token != fencing_token:
                    raise FencingTokenMismatchError(
                        f"Fencing token mismatch: presented {fencing_token}, active {lease.fencing_token}."
                    )
                raise LeaseAcquisitionError(f"Cannot renew lease '{lease_id}' (status '{lease.status}' or expired).")
            lease = session.query(TaskLeaseModel).filter_by(lease_id=lease_id).first()
            return _to_lease_dto(lease)

    @classmethod
    @with_db_retry(max_retries=3)
    def release_lease(
        cls,
        lease_id: str,
        worker_id: str,
        fencing_token: int,
        task_id: Optional[str] = None,
    ) -> bool:
        """Atomically release an active, unexpired lease owned by worker_id with fencing_token."""
        now = datetime.datetime.now(datetime.timezone.utc)
        with get_db_session() as session:
            query = session.query(TaskLeaseModel).filter(
                TaskLeaseModel.lease_id == lease_id,
                TaskLeaseModel.worker_id == worker_id,
                TaskLeaseModel.fencing_token == fencing_token,
                TaskLeaseModel.status == LeaseStatus.ACTIVE,
                TaskLeaseModel.lease_expires_at > now,
            )
            if task_id is not None:
                query = query.filter(TaskLeaseModel.task_id == task_id)
            updated = query.update(
                {TaskLeaseModel.status: LeaseStatus.RELEASED},
                synchronize_session=False,
            )
            session.commit()
            return updated == 1

    @classmethod
    @with_db_retry(max_retries=3)
    def verify_fencing_token(cls, task_id: str, fencing_token: int, worker_id: Optional[str] = None) -> bool:
        """Fail-closed validation requiring an active, unexpired lease matching token and queue counter."""
        if not isinstance(fencing_token, int) or isinstance(fencing_token, bool) or fencing_token <= 0:
            return False
        now = datetime.datetime.now(datetime.timezone.utc)
        with get_db_session() as session:
            active_lease = (
                session.query(TaskLeaseModel)
                .filter(TaskLeaseModel.task_id == task_id, TaskLeaseModel.status == LeaseStatus.ACTIVE)
                .order_by(TaskLeaseModel.fencing_token.desc())
                .first()
            )
            if not active_lease:
                return False

            exp_utc = (
                active_lease.lease_expires_at.replace(tzinfo=datetime.timezone.utc)
                if active_lease.lease_expires_at.tzinfo is None
                else active_lease.lease_expires_at
            )
            if exp_utc <= now:
                return False

            if active_lease.fencing_token != fencing_token:
                return False

            if worker_id and active_lease.worker_id != worker_id:
                return False

            q = session.query(QueueEntryModel).filter_by(task_id=task_id).first()
            if not q or q.current_fencing_token != active_lease.fencing_token:
                return False

            return True

    @classmethod
    @with_db_retry(max_retries=3)
    def get_expired_leases(cls) -> List[TaskLeaseDTO]:
        """Find all active leases that have passed their expiration timestamp."""
        now = datetime.datetime.now(datetime.timezone.utc)
        with get_db_session() as session:
            leases = (
                session.query(TaskLeaseModel)
                .filter(TaskLeaseModel.status == LeaseStatus.ACTIVE)
                .all()
            )
            expired = []
            for l in leases:
                exp_utc = l.lease_expires_at.replace(tzinfo=datetime.timezone.utc) if l.lease_expires_at.tzinfo is None else l.lease_expires_at
                if exp_utc < now:
                    expired.append(_to_lease_dto(l))
            return expired

    @classmethod
    @with_db_retry(max_retries=3)
    def expire_lease(cls, lease_id: str) -> bool:
        """Atomically mark an active, expired lease as EXPIRED and record audit event."""
        now = datetime.datetime.now(datetime.timezone.utc)
        with get_db_session() as session:
            updated = (
                session.query(TaskLeaseModel)
                .filter(
                    TaskLeaseModel.lease_id == lease_id,
                    TaskLeaseModel.status == LeaseStatus.ACTIVE,
                    TaskLeaseModel.lease_expires_at <= now,
                )
                .update({TaskLeaseModel.status: LeaseStatus.EXPIRED}, synchronize_session=False)
            )
            session.commit()
            if updated != 1:
                return False
            lease = session.query(TaskLeaseModel).filter_by(lease_id=lease_id).first()
            if lease:
                EventService.record_event(
                    task_id=lease.task_id,
                    event_type="TASK_LEASE_EXPIRED",
                    payload={"lease_id": lease.lease_id, "worker_id": lease.worker_id, "fencing_token": lease.fencing_token},
                )
            return True

    @classmethod
    @with_db_retry(max_retries=3)
    def reconcile_expired_lease(cls, lease_id: str, reason: Optional[str] = None) -> bool:
        """Atomically expire an overdue lease and reconcile task/queue state.

        Lock order: TaskModel (FOR UPDATE) -> TaskLeaseModel -> QueueEntryModel.
        Returns True only when this caller expired the lease and committed reconciliation.
        """
        now = datetime.datetime.now(datetime.timezone.utc)
        events_to_emit: List[tuple[str, str, Dict[str, Any]]] = []

        with get_db_session() as session:
            probe = session.query(TaskLeaseModel.task_id, TaskLeaseModel.worker_id, TaskLeaseModel.fencing_token, TaskLeaseModel.status).filter_by(lease_id=lease_id).first()
            if not probe or probe.status != LeaseStatus.ACTIVE:
                return False

            task_id = probe.task_id
            lease_worker_id = probe.worker_id
            lease_token = probe.fencing_token
            expiry_reason = reason or f"Lease {lease_id} expired on worker {lease_worker_id}"

            # Lock task row first to match acquire_lease() lock order on PostgreSQL.
            task_row = (
                session.query(TaskModel)
                .filter_by(task_id=task_id)
                .with_for_update()
                .first()
            )
            task_status = task_row.status if task_row is not None else None

            updated_lease = (
                session.query(TaskLeaseModel)
                .filter(
                    TaskLeaseModel.lease_id == lease_id,
                    TaskLeaseModel.task_id == task_id,
                    TaskLeaseModel.status == LeaseStatus.ACTIVE,
                    TaskLeaseModel.lease_expires_at <= now,
                )
                .update({TaskLeaseModel.status: LeaseStatus.EXPIRED}, synchronize_session=False)
            )
            if updated_lease != 1:
                session.rollback()
                return False

            events_to_emit.append(
                (
                    task_id,
                    "TASK_LEASE_EXPIRED",
                    {"lease_id": lease_id, "worker_id": lease_worker_id, "fencing_token": lease_token},
                )
            )

            q_row = session.query(QueueEntryModel).filter_by(task_id=task_id).first()
            if q_row is not None and q_row.status in ("RUNNING", "DISPATCHED") and (q_row.current_fencing_token or 0) == lease_token:
                if task_status in cls._TERMINAL_TASK_STATUSES:
                    # Preserve terminal task untouched; align stale queue row so it is never retried.
                    session.query(QueueEntryModel).filter(
                        QueueEntryModel.task_id == task_id,
                        QueueEntryModel.status.in_(("RUNNING", "DISPATCHED")),
                        QueueEntryModel.current_fencing_token == lease_token,
                    ).update(
                        {
                            QueueEntryModel.status: task_status,
                            QueueEntryModel.assigned_worker_id: None,
                            QueueEntryModel.dispatched_at: None,
                        },
                        synchronize_session=False,
                    )
                elif task_status in cls._PAUSED_TASK_STATUSES:
                    # Never requeue a task awaiting human approval or paused.
                    session.query(QueueEntryModel).filter(
                        QueueEntryModel.task_id == task_id,
                        QueueEntryModel.status.in_(("RUNNING", "DISPATCHED")),
                        QueueEntryModel.current_fencing_token == lease_token,
                    ).update(
                        {
                            QueueEntryModel.status: "PAUSED",
                            QueueEntryModel.assigned_worker_id: None,
                            QueueEntryModel.dispatched_at: None,
                        },
                        synchronize_session=False,
                    )
                else:
                    next_retry = q_row.retry_count + 1
                    retry_limit = q_row.retry_limit
                    if next_retry > retry_limit:
                        if task_row is not None:
                            session.query(TaskModel).filter(
                                TaskModel.task_id == task_id,
                                ~TaskModel.status.in_(cls._TERMINAL_TASK_STATUSES),
                            ).update(
                                {
                                    TaskModel.status: "FAILED",
                                    TaskModel.error: f"Retry limit exceeded ({next_retry}/{retry_limit}): {expiry_reason}",
                                    TaskModel.completed_at: now,
                                },
                                synchronize_session=False,
                            )
                        session.query(QueueEntryModel).filter(
                            QueueEntryModel.task_id == task_id,
                            QueueEntryModel.status.in_(("RUNNING", "DISPATCHED")),
                            QueueEntryModel.current_fencing_token == lease_token,
                        ).update(
                            {
                                QueueEntryModel.status: "FAILED",
                                QueueEntryModel.retry_count: next_retry,
                                QueueEntryModel.assigned_worker_id: None,
                                QueueEntryModel.dispatched_at: None,
                            },
                            synchronize_session=False,
                        )
                        events_to_emit.append(
                            (
                                task_id,
                                "TASK_RETRY_LIMIT_EXCEEDED",
                                {"retry_count": next_retry, "limit": retry_limit, "reason": expiry_reason},
                            )
                        )
                    else:
                        if task_row is not None:
                            session.query(TaskModel).filter(
                                TaskModel.task_id == task_id,
                                TaskModel.status.in_(("EXECUTING", "PLANNING", "REVIEWING")),
                            ).update(
                                {
                                    TaskModel.status: "RECOVERY_REQUIRED",
                                    TaskModel.error: f"Worker lease expired; queued for recovery ({next_retry}/{retry_limit}).",
                                },
                                synchronize_session=False,
                            )
                        session.query(QueueEntryModel).filter(
                            QueueEntryModel.task_id == task_id,
                            QueueEntryModel.status.in_(("RUNNING", "DISPATCHED")),
                            QueueEntryModel.current_fencing_token == lease_token,
                        ).update(
                            {
                                QueueEntryModel.status: "RECOVERY_REQUIRED",
                                QueueEntryModel.retry_count: next_retry,
                                QueueEntryModel.assigned_worker_id: None,
                                QueueEntryModel.dispatched_at: None,
                            },
                            synchronize_session=False,
                        )
                        events_to_emit.append(
                            (
                                task_id,
                                "TASK_WORKER_RECOVERED",
                                {"worker_id": lease_worker_id, "lease_id": lease_id, "fencing_token": lease_token},
                            )
                        )

            session.commit()

        for evt_task_id, evt_type, evt_payload in events_to_emit:
            EventService.record_event(task_id=evt_task_id, event_type=evt_type, payload=evt_payload)
        return True

    @classmethod
    @with_db_retry(max_retries=3)
    def reconcile_expired_leases(cls, reason: Optional[str] = None) -> List[str]:
        """Sweep and atomically reconcile all overdue active leases."""
        reconciled: List[str] = []
        for lease in cls.get_expired_leases():
            if cls.reconcile_expired_lease(lease.lease_id, reason=reason):
                reconciled.append(lease.lease_id)
        return reconciled

    @classmethod
    @with_db_retry(max_retries=3)
    def get_active_lease(cls, task_id: str) -> Optional[Dict[str, Any]]:
        """Get currently active lease information for a task."""
        with get_db_session() as session:
            lease = (
                session.query(TaskLeaseModel)
                .filter(TaskLeaseModel.task_id == task_id, TaskLeaseModel.status == LeaseStatus.ACTIVE)
                .order_by(TaskLeaseModel.fencing_token.desc())
                .first()
            )
            if not lease:
                return None
            return {
                "lease_id": lease.lease_id,
                "task_id": lease.task_id,
                "worker_id": lease.worker_id,
                "fencing_token": lease.fencing_token,
                "lease_started_at": lease.lease_started_at.isoformat() if lease.lease_started_at else None,
                "lease_expires_at": lease.lease_expires_at.isoformat() if lease.lease_expires_at else None,
                "renew_count": lease.renew_count,
                "status": lease.status,
            }
