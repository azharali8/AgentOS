"""
Phase 4C.4 regression tests for task-row serialization (SELECT ... FOR UPDATE),
both terminalization/acquisition interleavings, and deterministic rollback on
the conditional queue-update guard.

PostgreSQL runtime tests require a live PostgreSQL instance and are not executed
against SQLite; dialect compilation is checked directly.
"""

from __future__ import annotations

from contextlib import contextmanager
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker

from backend.app.db.models import Base, QueueEntryModel, TaskLeaseModel, TaskModel, WorkerModel
from backend.app.models.task import TaskStatus
from backend.app.services import task_lease as task_lease_mod
from backend.app.services import task_service as task_service_mod
from backend.app.services.event_service import EventService
from backend.app.services.task_lease import LeaseAcquisitionError, LeaseStatus, TaskLeaseService
from backend.app.services.task_queue import QueueStatus
from backend.app.services.task_service import TaskService
from backend.app.services.worker_manager import WorkerStatus


@pytest.fixture()
def lock_db(tmp_path, monkeypatch):
    db_file = tmp_path / "phase4c4.db"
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

    for mod in (task_lease_mod, task_service_mod):
        monkeypatch.setattr(mod, "get_db_session", _session_cm)
    monkeypatch.setattr(EventService, "record_event", lambda *a, **kw: None)

    yield SessionLocal
    engine.dispose()


def _seed(SessionLocal, queue_status=QueueStatus.QUEUED, task_status="PENDING") -> str:
    task_id = str(uuid4())
    with SessionLocal() as s:
        if not s.query(WorkerModel).filter_by(worker_id="wkr-a").first():
            s.add(
                WorkerModel(
                    worker_id="wkr-a",
                    hostname="host",
                    process_id=1,
                    capabilities=["CODING"],
                    status=WorkerStatus.READY,
                    max_tasks=2,
                    active_tasks=0,
                )
            )
        s.add(TaskModel(task_id=task_id, user_request="lock test", status=task_status, thread_id=task_id))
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


def test_acquire_lease_locks_task_row_for_update_on_postgresql(lock_db, monkeypatch):
    task_id = _seed(lock_db)
    seen_for_update = []
    orig_cm = task_lease_mod.get_db_session

    @contextmanager
    def _recording_cm():
        with orig_cm() as session:
            orig_query = session.query

            class _QueryProxy:
                def __init__(self, q, is_task):
                    self._q = q
                    self._is_task = is_task

                def filter_by(self, *args, **kwargs):
                    return _QueryProxy(self._q.filter_by(*args, **kwargs), self._is_task)

                def with_for_update(self, *args, **kwargs):
                    q2 = self._q.with_for_update(*args, **kwargs)
                    if self._is_task:
                        sql = str(q2.statement.compile(dialect=postgresql.dialect()))
                        seen_for_update.append(sql)
                    return _QueryProxy(q2, self._is_task)

                def __getattr__(self, name):
                    return getattr(self._q, name)

            def _wrapped_query(*args, **kwargs):
                q = orig_query(*args, **kwargs)
                if args and args[0] is TaskModel:
                    return _QueryProxy(q, True)
                return q

            session.query = _wrapped_query
            yield session

    monkeypatch.setattr(task_lease_mod, "get_db_session", _recording_cm)

    lease = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=60)
    assert lease.fencing_token == 1
    assert len(seen_for_update) == 1
    assert "FOR UPDATE" in seen_for_update[0]


def test_acquisition_wins_then_completion_and_lease_release_succeed(lock_db):
    task_id = _seed(lock_db, queue_status=QueueStatus.QUEUED, task_status="EXECUTING")
    lease = TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=60)

    # Normal worker completes task while holding its valid lease.
    assert TaskService.set_final_response(task_id, "ok", fencing_token=lease.fencing_token, worker_id="wkr-a") is True
    # Subsequent lease release still succeeds cleanly.
    assert TaskLeaseService.release_lease(lease.lease_id, "wkr-a", lease.fencing_token) is True

    # After terminalization, a new lease cannot be acquired.
    with pytest.raises(LeaseAcquisitionError, match="terminal"):
        TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=60)


def test_conditional_queue_update_zero_rows_rolls_back_pending_lease(lock_db, monkeypatch):
    task_id = _seed(lock_db, queue_status=QueueStatus.QUEUED, task_status="PENDING")
    orig_cm = task_lease_mod.get_db_session
    flipped = {"done": False}

    @contextmanager
    def _flip_before_update_cm():
        with orig_cm() as session:
            orig_query = session.query

            class _QueueQueryProxy:
                def __init__(self, q):
                    self._q = q

                def filter_by(self, *args, **kwargs):
                    return _QueueQueryProxy(self._q.filter_by(*args, **kwargs))

                def filter(self, *args, **kwargs):
                    if not flipped["done"]:
                        flipped["done"] = True
                        with orig_cm() as other:
                            other.query(QueueEntryModel).filter_by(task_id=task_id).update(
                                {"status": QueueStatus.CANCELLED}
                            )
                            other.commit()
                    return _QueueQueryProxy(self._q.filter(*args, **kwargs))

                def __getattr__(self, name):
                    return getattr(self._q, name)

            def _wrapped_query(*args, **kwargs):
                q = orig_query(*args, **kwargs)
                if args and args[0] is QueueEntryModel:
                    return _QueueQueryProxy(q)
                return q

            session.query = _wrapped_query
            yield session

    monkeypatch.setattr(task_lease_mod, "get_db_session", _flip_before_update_cm)

    with pytest.raises(LeaseAcquisitionError, match="no longer eligible"):
        TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=60)

    monkeypatch.setattr(task_lease_mod, "get_db_session", orig_cm)
    with lock_db() as s:
        assert s.query(TaskLeaseModel).filter_by(task_id=task_id).all() == []
        assert s.query(QueueEntryModel).filter_by(task_id=task_id).first().status == QueueStatus.CANCELLED


@pytest.mark.parametrize("ineligible_q", [QueueStatus.PAUSED, QueueStatus.CANCELLING])
def test_acquire_lease_rejects_paused_and_cancelling_queue_entries(lock_db, ineligible_q):
    task_id = _seed(lock_db, queue_status=ineligible_q, task_status="PENDING")
    with pytest.raises(LeaseAcquisitionError, match="no longer eligible"):
        TaskLeaseService.acquire_lease(task_id, "wkr-a", ttl_seconds=60)
    with lock_db() as s:
        assert s.query(TaskLeaseModel).filter_by(task_id=task_id).all() == []
