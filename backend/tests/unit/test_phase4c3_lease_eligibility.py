"""
Phase 4C.3 TDD regression tests for atomic queue and task eligibility checks
inside TaskLeaseService.acquire_lease().

Uses real file-backed SQLite databases and separate SQLAlchemy sessions.
"""

from __future__ import annotations

import datetime
import threading
from contextlib import contextmanager
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.app.db.models import Base, QueueEntryModel, TaskLeaseModel, TaskModel, WorkerModel
from backend.app.services import task_lease as task_lease_mod
from backend.app.services import task_scheduler as task_scheduler_mod
from backend.app.services.event_service import EventService
from backend.app.services.task_lease import LeaseAcquisitionError, LeaseStatus, TaskLeaseService
from backend.app.services.task_queue import QueueStatus
from backend.app.services.task_scheduler import TaskScheduler
from backend.app.services.worker_manager import WorkerStatus


@pytest.fixture()
def elig_db(tmp_path, monkeypatch):
    db_file = tmp_path / "phase4c3.db"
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

    for mod in (task_lease_mod, task_scheduler_mod):
        monkeypatch.setattr(mod, "get_db_session", _session_cm)
    monkeypatch.setattr(EventService, "record_event", lambda *a, **kw: None)

    yield SessionLocal
    engine.dispose()


def _seed(SessionLocal, queue_status=QueueStatus.QUEUED, task_status="PENDING", workers=("wkr-a", "wkr-b")) -> str:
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
        s.add(TaskModel(task_id=task_id, user_request="elig test", status=task_status, thread_id=task_id))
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


@pytest.mark.parametrize("terminal_q", [QueueStatus.CANCELLED, QueueStatus.COMPLETED, QueueStatus.FAILED])
def test_acquire_lease_rejects_terminal_queue_entries(elig_db, terminal_q):
    task_id = _seed(elig_db, queue_status=terminal_q, task_status="PENDING")

    with pytest.raises(LeaseAcquisitionError, match="no longer eligible|terminal"):
        TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=60)

    with elig_db() as s:
        q = s.query(QueueEntryModel).filter_by(task_id=task_id).first()
        leases = s.query(TaskLeaseModel).filter_by(task_id=task_id).all()
        assert q.status == terminal_q
        assert q.current_fencing_token == 0
        assert leases == []


@pytest.mark.parametrize("terminal_t", ["COMPLETED", "FAILED", "CANCELLED"])
def test_acquire_lease_rejects_terminal_task_even_if_queue_queued(elig_db, terminal_t):
    task_id = _seed(elig_db, queue_status=QueueStatus.QUEUED, task_status=terminal_t)

    with pytest.raises(LeaseAcquisitionError, match="terminal|no longer eligible"):
        TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=60)

    with elig_db() as s:
        t = s.query(TaskModel).filter_by(task_id=task_id).first()
        q = s.query(QueueEntryModel).filter_by(task_id=task_id).first()
        leases = s.query(TaskLeaseModel).filter_by(task_id=task_id).all()
        assert t.status == terminal_t
        assert q.status == QueueStatus.QUEUED
        assert leases == []


def test_stale_scheduler_candidate_cancelled_before_acquire_leaves_no_lease(elig_db, monkeypatch):
    from backend.app.services import distributed_lock as dl_mod

    task_id = _seed(elig_db, queue_status=QueueStatus.QUEUED, task_status="PENDING")
    monkeypatch.setattr(dl_mod.DistributedLock, "acquire", lambda *a, **kw: None)
    monkeypatch.setattr(dl_mod.DistributedLock, "release", lambda *a, **kw: None)

    orig_acquire = TaskLeaseService.acquire_lease

    def _cancel_then_acquire(tid, wid, *args, **kwargs):
        with elig_db() as s:
            s.query(QueueEntryModel).filter_by(task_id=tid).update({"status": QueueStatus.CANCELLED})
            s.commit()
        return orig_acquire(tid, wid, *args, **kwargs)

    monkeypatch.setattr(TaskLeaseService, "acquire_lease", _cancel_then_acquire)
    assert TaskScheduler.schedule_next() is None

    with elig_db() as s:
        assert s.query(QueueEntryModel).filter_by(task_id=task_id).first().status == QueueStatus.CANCELLED
        assert s.query(TaskLeaseModel).filter_by(task_id=task_id).all() == []


def test_recovery_required_and_expired_lease_replacement_still_succeed(elig_db):
    task_id = _seed(elig_db, queue_status=QueueStatus.RECOVERY_REQUIRED, task_status="EXECUTING")
    l1 = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=60)
    assert l1.fencing_token == 1

    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)
    with elig_db() as s:
        s.query(TaskLeaseModel).filter_by(lease_id=l1.lease_id).update({"lease_expires_at": past})
        s.commit()

    l2 = TaskLeaseService.acquire_lease(task_id, "wkr-b", ttl_seconds=60)
    assert l2.fencing_token == 2
    with elig_db() as s:
        assert s.query(QueueEntryModel).filter_by(task_id=task_id).first().status == QueueStatus.RUNNING
        active = s.query(TaskLeaseModel).filter_by(task_id=task_id, status=LeaseStatus.ACTIVE).all()
        assert len(active) == 1 and active[0].lease_id == l2.lease_id


def test_concurrent_acquire_on_queued_task_single_winner(elig_db):
    task_id = _seed(elig_db, queue_status=QueueStatus.QUEUED, task_status="PENDING")
    barrier = threading.Barrier(2)
    wins = []
    losses = []
    lock = threading.Lock()

    def _attempt(wid: str):
        barrier.wait(timeout=5)
        try:
            dto = TaskLeaseService.acquire_lease(task_id, wid, ttl_seconds=60)
            with lock:
                wins.append(dto)
        except LeaseAcquisitionError:
            with lock:
                losses.append(wid)

    t1 = threading.Thread(target=_attempt, args=("wkr-a",))
    t2 = threading.Thread(target=_attempt, args=("wkr-b",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(wins) == 1 and len(losses) == 1
    with elig_db() as s:
        q = s.query(QueueEntryModel).filter_by(task_id=task_id).first()
        active = s.query(TaskLeaseModel).filter_by(task_id=task_id, status=LeaseStatus.ACTIVE).all()
        assert q.status == QueueStatus.RUNNING
        assert len(active) == 1 and active[0].fencing_token == wins[0].fencing_token
