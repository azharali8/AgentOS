"""
Phase 4C.2 TDD regression tests for worker lease enforcement, fenced DB writes,
scheduler RUNNING->DISPATCHED regression, lease-loss signaling, and narrowed
IntegrityError classification.

Uses a real file-backed SQLite database and separate SQLAlchemy sessions.
"""

from __future__ import annotations

import datetime
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.app.db.models import Base, QueueEntryModel, TaskLeaseModel, TaskModel, WorkerModel
from backend.app.models.task import TaskStatus
from backend.app.services import task_lease as task_lease_mod
from backend.app.services import task_queue as task_queue_mod
from backend.app.services import task_scheduler as task_scheduler_mod
from backend.app.services import task_service as task_service_mod
from backend.app.services import worker_runtime as worker_runtime_mod
from backend.app.services.event_service import EventService
from backend.app.services.task_lease import LeaseAcquisitionError, LeaseStatus, TaskLeaseService
from backend.app.services.task_queue import QueueStatus, TaskQueue
from backend.app.services.task_scheduler import TaskScheduler
from backend.app.services.task_service import TaskService
from backend.app.services.worker_manager import WorkerStatus
from backend.app.services.worker_runtime import WorkerRuntime


@pytest.fixture()
def fencing_db(tmp_path, monkeypatch):
    db_file = tmp_path / "phase4c2_fencing.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 10},
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_conn, _conn_record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    @contextmanager
    def _session_cm():
        session = SessionLocal()
        try:
            yield session
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    for mod in (task_lease_mod, task_queue_mod, task_scheduler_mod, task_service_mod):
        monkeypatch.setattr(mod, "get_db_session", _session_cm)
    monkeypatch.setattr(EventService, "record_event", lambda *a, **kw: None)

    yield SessionLocal
    engine.dispose()


def _seed(SessionLocal, workers=("wkr-a", "wkr-b"), queue_status=QueueStatus.QUEUED, task_status="PENDING") -> str:
    task_id = str(uuid4())
    with SessionLocal() as s:
        for wid in workers:
            if not s.query(WorkerModel).filter_by(worker_id=wid).first():
                s.add(
                    WorkerModel(
                        worker_id=wid,
                        hostname="host",
                        process_id=1,
                        capabilities=["CODING"],
                        status=WorkerStatus.READY,
                        max_tasks=2,
                        active_tasks=0,
                    )
                )
        s.add(TaskModel(task_id=task_id, user_request="fence test", status=task_status, thread_id=task_id))
        s.add(
            QueueEntryModel(
                queue_id=f"q-{uuid4().hex[:10]}",
                task_id=task_id,
                priority=1,
                status=queue_status,
                required_capabilities=["CODING"],
                current_fencing_token=0,
                queue_metadata={},
            )
        )
        s.commit()
    return task_id


# ── A. WorkerRuntime rejects verify_fencing_token() == False ────────────────

def test_worker_runtime_aborts_when_verify_fencing_token_returns_false(fencing_db, monkeypatch):
    task_id = _seed(fencing_db, workers=("wkr-a",))
    monkeypatch.setattr(TaskLeaseService, "verify_fencing_token", lambda *a, **kw: False)
    monkeypatch.setattr(
        worker_runtime_mod.MultiAgentService,
        "start_task",
        lambda *a, **kw: pytest.fail("graph must not execute when verify_fencing_token returns False"),
    )
    monkeypatch.setattr(worker_runtime_mod.WorkerManager, "heartbeat", lambda *a, **kw: None)

    rt = WorkerRuntime(worker_id="wkr-a")
    rt._execute_task(task_id, "lease-fake", fencing_token=1)

    with fencing_db() as s:
        assert s.query(TaskModel).filter_by(task_id=task_id).first().status == "PENDING"


# ── B. Scheduler does not regress RUNNING back to DISPATCHED ────────────────

def test_scheduler_preserves_running_status_after_lease_acquisition(fencing_db, monkeypatch):
    task_id = _seed(fencing_db, workers=("wkr-a",))
    from backend.app.services import distributed_lock as dl_mod
    monkeypatch.setattr(dl_mod.DistributedLock, "acquire", lambda *a, **kw: None)
    monkeypatch.setattr(dl_mod.DistributedLock, "release", lambda *a, **kw: None)

    dispatched = TaskScheduler.schedule_next()
    assert dispatched is not None
    assert dispatched[0] == task_id and dispatched[1] == "wkr-a"

    with fencing_db() as s:
        q = s.query(QueueEntryModel).filter_by(task_id=task_id).first()
        assert q.status == QueueStatus.RUNNING
        assert q.current_fencing_token == dispatched[2]


# ── C & E. Fenced TaskQueue.update_status() and TaskService writes ──────────

def test_stale_and_expired_workers_cannot_update_queue_or_task_state(fencing_db):
    task_id = _seed(fencing_db)
    la = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=60)

    # Current active owner can update queue and task
    assert TaskQueue.update_status(task_id, QueueStatus.RUNNING, worker_id="wkr-a", fencing_token=la.fencing_token) is True
    assert TaskService.update_task_status(task_id, TaskStatus.EXECUTING, fencing_token=la.fencing_token, worker_id="wkr-a") is True

    # Expire A's lease -> even matching token cannot authorize writes
    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=10)
    with fencing_db() as s:
        s.query(TaskLeaseModel).filter_by(lease_id=la.lease_id).update({"lease_expires_at": past})
        s.commit()

    assert TaskQueue.update_status(task_id, QueueStatus.FAILED, worker_id="wkr-a", fencing_token=la.fencing_token) is False
    assert TaskService.set_error(task_id, "stale err", fencing_token=la.fencing_token, worker_id="wkr-a") is False
    assert TaskService.set_final_response(task_id, "stale ok", fencing_token=la.fencing_token, worker_id="wkr-a") is False

    # Worker B acquires newer lease -> A still blocked, B succeeds
    lb = TaskLeaseService.acquire_lease(task_id, "wkr-b", ttl_seconds=60)
    assert lb.fencing_token > la.fencing_token
    assert TaskQueue.update_status(task_id, QueueStatus.FAILED, worker_id="wkr-a", fencing_token=la.fencing_token) is False
    assert TaskService.set_error(task_id, "stale err", fencing_token=la.fencing_token, worker_id="wkr-a") is False
    assert TaskService.set_final_response(task_id, "stale ok", fencing_token=la.fencing_token, worker_id="wkr-a") is False

    # B can persist valid completion
    assert TaskService.set_final_response(task_id, "winner b", fencing_token=lb.fencing_token, worker_id="wkr-b") is True
    assert TaskQueue.update_status(task_id, QueueStatus.COMPLETED, worker_id="wkr-b", fencing_token=lb.fencing_token) is True

    # Trusted control-plane transition without fencing_token still works on non-terminal entry
    task2 = _seed(fencing_db)
    assert TaskQueue.update_status(task2, QueueStatus.PAUSED) is True
    assert TaskService.update_task_status(task2, TaskStatus.PAUSED) is True


# ── D. Heartbeat failure sets per-task lease_lost event ─────────────────────

def test_heartbeat_renewal_failure_sets_per_task_lease_loss_event(monkeypatch):
    rt = WorkerRuntime(worker_id="wkr-a", heartbeat_interval_seconds=0.05)
    loss_a = threading.Event()
    loss_b = threading.Event()
    rt._active_tasks["task-a"] = {"lease_id": "la", "fencing_token": 1, "lease_lost": loss_a}
    rt._active_tasks["task-b"] = {"lease_id": "lb", "fencing_token": 2, "lease_lost": loss_b}

    def _fake_renew(lease_id, worker_id, fencing_token):
        if lease_id == "la":
            raise LeaseAcquisitionError("lease expired")

    monkeypatch.setattr(TaskLeaseService, "renew_lease", _fake_renew)
    monkeypatch.setattr(worker_runtime_mod.WorkerManager, "heartbeat", lambda *a, **kw: None)

    rt._running = True
    t = threading.Thread(target=rt._heartbeat_loop, daemon=True)
    t.start()
    assert loss_a.wait(timeout=2.0) is True
    assert loss_b.is_set() is False
    rt._running = False
    t.join(timeout=2.0)


# ── F. Narrow IntegrityError classification ─────────────────────────────────

def test_unrelated_integrity_error_propagates_not_masked(fencing_db):
    # Nonexistent task_id and worker_id trigger FK IntegrityError, NOT lease conflict
    with pytest.raises(IntegrityError):
        TaskLeaseService.acquire_lease("missing-task-fk", "missing-worker-fk", ttl_seconds=60)


def test_is_lease_conflict_exact_constraints_only():
    def _ie(msg: str, constraint_name: str | None = None, pgcode: str | None = None) -> IntegrityError:
        class _Orig(Exception):
            pass
        orig = _Orig(msg)
        if constraint_name is not None:
            orig.diag = SimpleNamespace(constraint_name=constraint_name)
        if pgcode is not None:
            orig.pgcode = pgcode
        return IntegrityError("INSERT INTO task_leases ...", {}, orig)

    # Recognized constraints
    assert TaskLeaseService._is_lease_conflict(_ie("duplicate", constraint_name="uq_task_leases_one_active_per_task")) is True
    assert TaskLeaseService._is_lease_conflict(_ie("duplicate", constraint_name="uq_task_leases_task_fencing_token")) is True
    assert TaskLeaseService._is_lease_conflict(_ie("UNIQUE constraint failed: task_leases.task_id")) is True
    assert TaskLeaseService._is_lease_conflict(_ie("UNIQUE constraint failed: task_leases.task_id, task_leases.fencing_token")) is True

    # Unrelated unique/PK/PG errors must NOT be classified as lease conflicts
    assert TaskLeaseService._is_lease_conflict(_ie("UNIQUE constraint failed: task_leases.lease_id")) is False
    assert TaskLeaseService._is_lease_conflict(_ie("duplicate key on task_leases", constraint_name="task_leases_pkey", pgcode="23505")) is False
    assert TaskLeaseService._is_lease_conflict(_ie("FOREIGN KEY constraint failed")) is False
    assert TaskLeaseService._is_lease_conflict(_ie("NOT NULL constraint failed: task_leases.worker_id")) is False


# ── G. Nested MultiAgentService worker fencing & incomplete identity ────────

def test_incomplete_fencing_identity_rejected(fencing_db):
    task_id = _seed(fencing_db)
    la = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=60)

    # fencing_token without worker_id must fail closed
    assert TaskService.update_task_status(task_id, TaskStatus.EXECUTING, fencing_token=la.fencing_token) is False
    assert TaskService.set_final_response(task_id, "bad", fencing_token=la.fencing_token) is False
    assert TaskService.set_error(task_id, "bad", fencing_token=la.fencing_token) is False
    assert TaskQueue.update_status(task_id, QueueStatus.RUNNING, fencing_token=la.fencing_token) is False

    # worker_id without fencing_token must fail closed on TaskService
    assert TaskService.update_task_status(task_id, TaskStatus.EXECUTING, worker_id="wkr-a") is False


def test_nested_multi_agent_start_task_rejects_stale_worker_writes(fencing_db, monkeypatch):
    from backend.app.services import multi_agent_service as ma_mod
    from backend.app.services.multi_agent_service import MultiAgentService

    task_id = _seed(fencing_db, workers=("wkr-a", "wkr-b"), task_status="PENDING")
    with fencing_db() as s:
        instruction = s.query(TaskModel).filter_by(task_id=task_id).first().user_request

    la = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=60)
    lb_holder: dict[str, int] = {}

    class _FakeSnap:
        next = ()
        values = {}

    class _ReassignMidGraph:
        def invoke(self, state, config=None):
            # Expire Worker A and let Worker B acquire a newer lease mid-execution
            past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)
            with fencing_db() as s:
                s.query(TaskLeaseModel).filter_by(lease_id=la.lease_id).update({"lease_expires_at": past})
                s.commit()
            lb = TaskLeaseService.acquire_lease(task_id, "wkr-b", ttl_seconds=60)
            lb_holder["token"] = lb.fencing_token
            # Worker B writes its own in-progress status
            assert TaskService.update_task_status(task_id, TaskStatus.EXECUTING, fencing_token=lb.fencing_token, worker_id="wkr-b") is True
            return {"task_id": task_id, "status": "COMPLETED", "final_response": "stale A response"}

        def get_state(self, config):
            return _FakeSnap()

    class _DummyProvider:
        model = "AGENTOS_AUTO"

    monkeypatch.setattr("backend.app.llm.factory.get_llm_provider", lambda: _DummyProvider())
    monkeypatch.setattr(ma_mod, "get_multi_agent_graph", lambda: _ReassignMidGraph())

    MultiAgentService.start_task(
        instruction=instruction,
        sync=True,
        task_id=task_id,
        fencing_token=la.fencing_token,
        worker_id="wkr-a",
    )

    with fencing_db() as s:
        t = s.query(TaskModel).filter_by(task_id=task_id).first()
        # Stale Worker A's COMPLETED + final_response MUST have been rejected
        assert t.status == "EXECUTING"
        assert t.final_response is None

    # Worker B can still persist valid completion
    assert TaskService.set_final_response(task_id, "valid B response", fencing_token=lb_holder["token"], worker_id="wkr-b") is True
    with fencing_db() as s:
        t = s.query(TaskModel).filter_by(task_id=task_id).first()
        assert t.status == "COMPLETED"
        assert t.final_response == "valid B response"


def test_concurrent_schedulers_single_winner_no_status_regression(fencing_db, monkeypatch):
    from backend.app.services import distributed_lock as dl_mod

    task_id = _seed(fencing_db, workers=("wkr-a", "wkr-b"))
    monkeypatch.setattr(dl_mod.DistributedLock, "acquire", lambda *a, **kw: None)
    monkeypatch.setattr(dl_mod.DistributedLock, "release", lambda *a, **kw: None)

    barrier = threading.Barrier(2)
    results = []
    lock = threading.Lock()

    def _sched():
        barrier.wait(timeout=5)
        res = TaskScheduler.schedule_next()
        with lock:
            results.append(res)

    t1 = threading.Thread(target=_sched)
    t2 = threading.Thread(target=_sched)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    assert winners[0][0] == task_id
    with fencing_db() as s:
        q = s.query(QueueEntryModel).filter_by(task_id=task_id).first()
        assert q.status == QueueStatus.RUNNING
        active = s.query(TaskLeaseModel).filter_by(task_id=task_id, status=LeaseStatus.ACTIVE).all()
        assert len(active) == 1
