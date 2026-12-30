"""
Phase 4D tests: Crash recovery, atomic lease reconciliation, checkpoint-aware resume,
and scheduler/worker concurrency guarantees.
"""

from __future__ import annotations

import datetime
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import event

from backend.app.db.database import Base, get_db_session
from backend.app.db.models import QueueEntryModel, TaskLeaseModel, TaskModel, WorkerModel
from backend.app.models.task import TaskStatus
from backend.app.services.event_service import EventService
from backend.app.services.multi_agent_service import MultiAgentService
from backend.app.services.recovery_service import RecoveryService
from backend.app.services.task_lease import LeaseAcquisitionError, LeaseStatus, TaskLeaseService
from backend.app.services.task_queue import QueueStatus, TaskQueue
from backend.app.services.task_scheduler import TaskScheduler
from backend.app.services.task_service import TaskService
from backend.app.services.worker_manager import WorkerStatus


def _new_task_id(prefix: str = "p4d") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _seed_task_and_worker(task_id: str, worker_id: str = "wkr-old", status: str = "EXECUTING", retry_limit: int = 3):
    now = datetime.datetime.now(datetime.timezone.utc)
    with get_db_session() as session:
        if not session.query(WorkerModel).filter_by(worker_id=worker_id).first():
            session.add(
                WorkerModel(
                    worker_id=worker_id,
                    hostname="test-host",
                    process_id=1234,
                    capabilities=["CODING"],
                    active_tasks=1,
                    max_tasks=2,
                    status=WorkerStatus.READY,
                    last_heartbeat=now,
                    started_at=now,
                    worker_metadata={},
                )
            )
        session.add(
            TaskModel(
                task_id=task_id,
                user_request="Recoverable task",
                status=status,
                thread_id=task_id,
                task_metadata={},
            )
        )
        session.add(
            QueueEntryModel(
                queue_id=f"q-{task_id}",
                task_id=task_id,
                priority=1,
                status=QueueStatus.QUEUED,
                required_capabilities=["CODING"],
                enqueued_at=now,
                retry_count=0,
                retry_limit=retry_limit,
                current_fencing_token=0,
                queue_metadata={},
            )
        )
        session.commit()


def _expire_active_lease(lease_id: str, seconds_ago: int = 10):
    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds_ago)
    with get_db_session() as session:
        session.query(TaskLeaseModel).filter_by(lease_id=lease_id).update(
            {TaskLeaseModel.lease_expires_at: past},
            synchronize_session=False,
        )
        session.commit()


def test_reconcile_rejects_unexpired_active_lease():
    task_id = _new_task_id()
    _seed_task_and_worker(task_id, "wkr-a", status=TaskStatus.EXECUTING.value)
    lease = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=60)

    assert TaskLeaseService.reconcile_expired_lease(lease.lease_id) is False

    with get_db_session() as session:
        lease_row = session.query(TaskLeaseModel).filter_by(lease_id=lease.lease_id).first()
        q_row = session.query(QueueEntryModel).filter_by(task_id=task_id).first()
        t_row = session.query(TaskModel).filter_by(task_id=task_id).first()
        assert lease_row.status == LeaseStatus.ACTIVE
        assert q_row.status == QueueStatus.RUNNING
        assert q_row.retry_count == 0
        assert t_row.status == TaskStatus.EXECUTING.value


def test_reconcile_expired_lease_atomic_and_idempotent():
    task_id = _new_task_id()
    _seed_task_and_worker(task_id, "wkr-a", status=TaskStatus.EXECUTING.value)
    lease = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=30)
    _expire_active_lease(lease.lease_id)

    events = []
    with patch.object(EventService, "record_event", side_effect=lambda *a, **kw: events.append((a, kw))):
        assert TaskLeaseService.reconcile_expired_lease(lease.lease_id) is True
        assert TaskLeaseService.reconcile_expired_lease(lease.lease_id) is False

    with get_db_session() as session:
        lease_row = session.query(TaskLeaseModel).filter_by(lease_id=lease.lease_id).first()
        q_row = session.query(QueueEntryModel).filter_by(task_id=task_id).first()
        t_row = session.query(TaskModel).filter_by(task_id=task_id).first()
        assert lease_row.status == LeaseStatus.EXPIRED
        assert q_row.status == QueueStatus.RECOVERY_REQUIRED
        assert q_row.retry_count == 1
        assert q_row.current_fencing_token == lease.fencing_token
        assert q_row.assigned_worker_id is None
        assert t_row.status == TaskStatus.RECOVERY_REQUIRED.value

    event_types = [a[1] if len(a) > 1 else kw.get("event_type") for a, kw in events]
    assert event_types.count("TASK_LEASE_EXPIRED") == 1
    assert event_types.count("TASK_WORKER_RECOVERED") == 1


def test_competing_recovery_attempts_have_single_winner():
    task_id = _new_task_id()
    _seed_task_and_worker(task_id, "wkr-a", status=TaskStatus.EXECUTING.value)
    lease = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=30)
    _expire_active_lease(lease.lease_id)

    barrier = threading.Barrier(2)
    results = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        won = TaskLeaseService.reconcile_expired_lease(lease.lease_id)
        with lock:
            results.append(won)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert sorted(results) == [False, True]
    with get_db_session() as session:
        q_row = session.query(QueueEntryModel).filter_by(task_id=task_id).first()
        assert q_row.retry_count == 1
        assert q_row.status == QueueStatus.RECOVERY_REQUIRED


def test_reconcile_preserves_waiting_approval_and_blocks_acquire():
    task_id = _new_task_id()
    _seed_task_and_worker(task_id, "wkr-a", status=TaskStatus.EXECUTING.value)
    lease = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=30)

    # Task enters WAITING_APPROVAL before lease expires.
    with get_db_session() as session:
        session.query(TaskModel).filter_by(task_id=task_id).update(
            {TaskModel.status: TaskStatus.WAITING_APPROVAL.value},
            synchronize_session=False,
        )
        session.commit()
    _expire_active_lease(lease.lease_id)

    assert TaskLeaseService.reconcile_expired_lease(lease.lease_id) is True

    with get_db_session() as session:
        t_row = session.query(TaskModel).filter_by(task_id=task_id).first()
        q_row = session.query(QueueEntryModel).filter_by(task_id=task_id).first()
        l_row = session.query(TaskLeaseModel).filter_by(lease_id=lease.lease_id).first()
        assert l_row.status == LeaseStatus.EXPIRED
        assert t_row.status == TaskStatus.WAITING_APPROVAL.value
        assert q_row.status == QueueStatus.PAUSED
        assert q_row.retry_count == 0

    with pytest.raises(LeaseAcquisitionError):
        TaskLeaseService.acquire_lease(task_id, "wkr-b")


def test_reconcile_never_reactivates_terminal_task():
    task_id = _new_task_id()
    _seed_task_and_worker(task_id, "wkr-a", status=TaskStatus.EXECUTING.value)
    lease = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=30)

    with get_db_session() as session:
        session.query(TaskModel).filter_by(task_id=task_id).update(
            {TaskModel.status: TaskStatus.COMPLETED.value},
            synchronize_session=False,
        )
        session.commit()
    _expire_active_lease(lease.lease_id)

    assert TaskLeaseService.reconcile_expired_lease(lease.lease_id) is True

    with get_db_session() as session:
        t_row = session.query(TaskModel).filter_by(task_id=task_id).first()
        q_row = session.query(QueueEntryModel).filter_by(task_id=task_id).first()
        assert t_row.status == TaskStatus.COMPLETED.value
        assert q_row.status == QueueStatus.COMPLETED
        assert q_row.retry_count == 0


def test_reconcile_retry_exhaustion_fails_task_and_queue_in_lock_order():
    task_id = _new_task_id()
    _seed_task_and_worker(task_id, "wkr-a", status=TaskStatus.EXECUTING.value, retry_limit=0)
    lease = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=30)
    _expire_active_lease(lease.lease_id)

    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        upper = statement.strip().upper()
        if upper.startswith("SELECT ") and "FROM TASKS" in upper:
            statements.append("lock_tasks")
        elif upper.startswith("UPDATE TASKS "):
            statements.append("update_tasks")
        elif upper.startswith("UPDATE TASK_LEASES "):
            statements.append("update_task_leases")
        elif upper.startswith("UPDATE TASK_QUEUE "):
            statements.append("update_task_queue")

    from backend.app.db.database import engine
    event.listen(engine, "before_cursor_execute", capture)
    events = []
    try:
        with patch.object(EventService, "record_event", side_effect=lambda *a, **kw: events.append((a, kw))):
            assert TaskLeaseService.reconcile_expired_lease(lease.lease_id) is True
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert statements == ["lock_tasks", "update_task_leases", "update_tasks", "update_task_queue"]
    with get_db_session() as session:
        t_row = session.query(TaskModel).filter_by(task_id=task_id).first()
        q_row = session.query(QueueEntryModel).filter_by(task_id=task_id).first()
        assert t_row.status == TaskStatus.FAILED.value
        assert q_row.status == QueueStatus.FAILED
        assert q_row.retry_count == 1
    event_types = [a[1] if len(a) > 1 else kw.get("event_type") for a, kw in events]
    assert "TASK_RETRY_LIMIT_EXCEEDED" in event_types


def test_scheduler_reconciles_expired_lease_and_stale_worker_is_fenced_out():
    task_id = _new_task_id()
    unique_cap = f"CAP_{uuid.uuid4().hex[:8]}"
    _seed_task_and_worker(task_id, "wkr-old", status=TaskStatus.EXECUTING.value)
    _seed_task_and_worker(_new_task_id("dummy"), "wkr-new", status=TaskStatus.COMPLETED.value)
    old_lease = TaskLeaseService.acquire_lease(task_id, "wkr-old", ttl_seconds=30)
    _expire_active_lease(old_lease.lease_id)

    # Mark old worker offline and scope queue priority/capability so scheduler targets this task deterministically.
    with get_db_session() as session:
        session.query(QueueEntryModel).filter_by(task_id=task_id).update(
            {QueueEntryModel.priority: -1, QueueEntryModel.required_capabilities: [unique_cap]},
            synchronize_session=False,
        )
        session.query(WorkerModel).filter_by(worker_id="wkr-old").update(
            {WorkerModel.status: WorkerStatus.OFFLINE}, synchronize_session=False
        )
        session.query(WorkerModel).filter_by(worker_id="wkr-new").update(
            {
                WorkerModel.status: WorkerStatus.READY,
                WorkerModel.active_tasks: 0,
                WorkerModel.max_tasks: 2,
                WorkerModel.capabilities: [unique_cap],
            },
            synchronize_session=False,
        )
        session.commit()

    dispatched = TaskScheduler.schedule_next(scheduler_id="sched-test")
    assert dispatched is not None
    new_task_id, new_worker_id, new_token = dispatched
    assert new_task_id == task_id
    assert new_worker_id == "wkr-new"
    assert new_token > old_lease.fencing_token

    # Old worker attempts stale writes; both must fail closed.
    assert TaskService.update_task_status(task_id, TaskStatus.COMPLETED, fencing_token=old_lease.fencing_token, worker_id="wkr-old") is False
    assert TaskQueue.update_status(task_id, QueueStatus.COMPLETED, worker_id="wkr-old", fencing_token=old_lease.fencing_token) is False


def test_multi_agent_start_task_respects_pending_approval_checkpoint():
    task_id = _new_task_id("ckpt-appr")
    _seed_task_and_worker(task_id, "wkr-a", status=TaskStatus.PLANNING.value)
    lease = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=30)

    mock_graph = MagicMock()
    mock_graph.get_state.return_value = SimpleNamespace(
        values={"task_id": task_id},
        next=("approval_node",),
        tasks=(SimpleNamespace(interrupts=(SimpleNamespace(value={"kind": "approval"}),)),),
    )
    mock_provider = MagicMock()
    mock_provider.model = "mock-model"

    with patch("backend.app.services.multi_agent_service.get_multi_agent_graph", return_value=mock_graph), \
         patch("backend.app.llm.factory.get_llm_provider", return_value=mock_provider):
        result = MultiAgentService.start_task(
            instruction="Recoverable task",
            sync=True,
            task_id=task_id,
            fencing_token=lease.fencing_token,
            worker_id="wkr-a",
        )

    assert mock_graph.invoke.call_count == 0
    assert result.status == TaskStatus.WAITING_APPROVAL


def test_multi_agent_start_task_resumes_mid_graph_checkpoint():
    task_id = _new_task_id("ckpt-mid")
    _seed_task_and_worker(task_id, "wkr-a", status=TaskStatus.RECOVERY_REQUIRED.value)
    lease = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=30)

    mock_graph = MagicMock()
    mock_graph.get_state.return_value = SimpleNamespace(
        values={"task_id": task_id, "status": "EXECUTING"},
        next=("coding_node",),
        tasks=(),
    )
    mock_graph.invoke.return_value = {"status": "COMPLETED", "final_response": "resumed ok"}
    mock_provider = MagicMock()
    mock_provider.model = "mock-model"

    with patch("backend.app.services.multi_agent_service.get_multi_agent_graph", return_value=mock_graph), \
         patch("backend.app.llm.factory.get_llm_provider", return_value=mock_provider):
        result = MultiAgentService.start_task(
            instruction="Recoverable task",
            sync=True,
            task_id=task_id,
            fencing_token=lease.fencing_token,
            worker_id="wkr-a",
        )

    assert mock_graph.invoke.call_count == 1
    assert mock_graph.invoke.call_args[0][0] is None
    assert result.status == TaskStatus.COMPLETED
    assert result.final_response == "resumed ok"


def test_recovery_service_uses_atomic_reconciliation_without_duplicate_events():
    task_id = _new_task_id("rec-svc")
    _seed_task_and_worker(task_id, "wkr-a", status=TaskStatus.EXECUTING.value)
    lease = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=30)
    _expire_active_lease(lease.lease_id)

    events = []
    with patch.object(EventService, "record_event", side_effect=lambda *a, **kw: events.append((a, kw))):
        summary1 = RecoveryService.recover_tasks_on_startup()
        summary2 = RecoveryService.recover_tasks_on_startup()

    assert summary1["expired_leases_recovered"] >= 1
    assert summary2["expired_leases_recovered"] == 0
    recovered_for_task = [
        kw for a, kw in events
        if (len(a) > 1 and a[1] == "TASK_WORKER_RECOVERED" and a[0] == task_id)
        or (kw.get("event_type") == "TASK_WORKER_RECOVERED" and kw.get("task_id") == task_id)
    ]
    assert len(recovered_for_task) == 1
