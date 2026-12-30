"""
Phase 4B.1 TDD regression tests for atomic claiming in SQLite TaskQueue.dequeue().

Uses a real file-backed SQLite database and separate SQLAlchemy sessions
(never mocks the database transaction for concurrency assertions).
"""

from __future__ import annotations

import datetime
import sqlite3
import threading
from contextlib import contextmanager
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.app.db.models import Base, QueueEntryModel, TaskModel, WorkerModel
from backend.app.models.task import TaskPriority
from backend.app.services import task_queue as task_queue_mod
from backend.app.services.event_service import EventService
from backend.app.services.task_queue import QueueStatus, TaskQueue


@pytest.fixture()
def queue_db(tmp_path, monkeypatch):
    """Isolated file-backed SQLite DB with separate sessions per worker."""
    db_file = tmp_path / "phase4b1_queue.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 10},
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_conn, _conn_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    @contextmanager
    def _test_session():
        session = SessionLocal()
        try:
            yield session
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr(task_queue_mod, "get_db_session", _test_session)
    monkeypatch.setattr(EventService, "record_event", lambda *a, **kw: None)

    yield SessionLocal
    engine.dispose()


def _seed_task_and_queue(
    SessionLocal,
    priority: int = 2,
    status: str = QueueStatus.QUEUED,
    required_capabilities: list[str] | None = None,
    retry_count: int = 0,
    enqueued_at: datetime.datetime | None = None,
    worker_ids: tuple[str, ...] = (),
) -> tuple[str, str]:
    task_id = str(uuid4())
    queue_id = f"q-{uuid4().hex[:12]}"
    with SessionLocal() as session:
        for wid in worker_ids:
            if not session.query(WorkerModel).filter_by(worker_id=wid).first():
                session.add(
                    WorkerModel(
                        worker_id=wid,
                        hostname="test-host",
                        process_id=1234,
                        capabilities=["CODING"],
                        status="ONLINE",
                        max_tasks=2,
                    )
                )
        session.add(
            TaskModel(
                task_id=task_id,
                user_request=f"task-{task_id[:6]}",
                status="PENDING",
                thread_id=task_id,
            )
        )
        session.add(
            QueueEntryModel(
                queue_id=queue_id,
                task_id=task_id,
                priority=priority,
                status=status,
                required_capabilities=required_capabilities or [],
                retry_count=retry_count,
                enqueued_at=enqueued_at or datetime.datetime.now(datetime.timezone.utc),
                queue_metadata={"origin": "phase4b1-test"},
            )
        )
        session.commit()
    return task_id, queue_id


# ── 1. Single queued entry, two concurrent workers ──────────────────────────

def test_single_entry_two_concurrent_workers_exactly_one_claim(queue_db, monkeypatch):
    task_id, queue_id = _seed_task_and_queue(queue_db, worker_ids=("wkr-a", "wkr-b"))

    # Synchronize both workers after they read candidates, before claiming,
    # to deterministically expose the check-then-write race window.
    read_barrier = threading.Barrier(2)
    orig_session_cm = task_queue_mod.get_db_session

    @contextmanager
    def _synced_session():
        with orig_session_cm() as session:
            orig_query = session.query

            class _SyncedQueryProxy:
                def __init__(self, q):
                    self._q = q

                def filter(self, *args, **kwargs):
                    return _SyncedQueryProxy(self._q.filter(*args, **kwargs))

                def all(self):
                    rows = self._q.all()
                    try:
                        read_barrier.wait(timeout=2.0)
                    except threading.BrokenBarrierError:
                        pass
                    return rows

                def __getattr__(self, name):
                    return getattr(self._q, name)

            def _wrapped_query(*args, **kwargs):
                q = orig_query(*args, **kwargs)
                if args and args[0] is QueueEntryModel:
                    return _SyncedQueryProxy(q)
                return q

            session.query = _wrapped_query
            yield session

    monkeypatch.setattr(task_queue_mod, "get_db_session", _synced_session)

    results = []
    lock = threading.Lock()

    def _worker(wid: str):
        entry = TaskQueue.dequeue(assigned_worker_id=wid)
        with lock:
            results.append(entry)

    t1 = threading.Thread(target=_worker, args=("wkr-a",))
    t2 = threading.Thread(target=_worker, args=("wkr-b",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    claimed = [r for r in results if r is not None]
    assert len(claimed) == 1, f"Expected exactly 1 claim, got {len(claimed)}: {results}"
    assert claimed[0].queue_id == queue_id
    assert claimed[0].task_id == task_id
    assert claimed[0].status == QueueStatus.DISPATCHED

    with queue_db() as session:
        rows = session.query(QueueEntryModel).all()
        assert len(rows) == 1
        assert rows[0].status == QueueStatus.DISPATCHED


# ── 2. Multiple queued entries, concurrent workers claim distinct items ─────

def test_multiple_entries_claimed_distinctly_and_by_priority(queue_db):
    base_time = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=10)
    _, q_low = _seed_task_and_queue(queue_db, priority=3, enqueued_at=base_time)
    _, q_high = _seed_task_and_queue(queue_db, priority=0, enqueued_at=base_time)

    # Sequential priority check
    first = TaskQueue.dequeue(assigned_worker_id=None)
    second = TaskQueue.dequeue(assigned_worker_id=None)
    assert first is not None and first.queue_id == q_high
    assert second is not None and second.queue_id == q_low
    assert TaskQueue.dequeue() is None

    # Concurrent distinct claims for 2 fresh entries
    _, q1 = _seed_task_and_queue(queue_db, priority=1, enqueued_at=base_time)
    _, q2 = _seed_task_and_queue(queue_db, priority=1, enqueued_at=base_time)

    barrier = threading.Barrier(2)
    claimed_ids: list[str] = []
    lock = threading.Lock()

    def _worker():
        barrier.wait(timeout=5)
        entry = TaskQueue.dequeue()
        if entry is not None:
            with lock:
                claimed_ids.append(entry.queue_id)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert sorted(claimed_ids) == sorted([q1, q2])


# ── 3. Losing conditional update falls through to next eligible entry ───────

def test_losing_conditional_update_never_returns_lost_candidate(queue_db, monkeypatch):
    _, q_first = _seed_task_and_queue(queue_db, priority=0)
    _, q_second = _seed_task_and_queue(queue_db, priority=1)

    orig_session_cm = task_queue_mod.get_db_session
    steal_done = {"done": False}

    @contextmanager
    def _stealing_session():
        with orig_session_cm() as session:
            orig_query = session.query

            class _StealQueryProxy:
                def __init__(self, q):
                    self._q = q

                def filter(self, *args, **kwargs):
                    return _StealQueryProxy(self._q.filter(*args, **kwargs))

                def all(self):
                    rows = self._q.all()
                    if not steal_done["done"]:
                        steal_done["done"] = True
                        # Another session claims q_first before this session updates.
                        with orig_session_cm() as other:
                            other.query(QueueEntryModel).filter(
                                QueueEntryModel.queue_id == q_first
                            ).update({QueueEntryModel.status: QueueStatus.DISPATCHED}, synchronize_session=False)
                            other.commit()
                    return rows

                def __getattr__(self, name):
                    return getattr(self._q, name)

            def _wrapped_query(*args, **kwargs):
                q = orig_query(*args, **kwargs)
                if args and args[0] is QueueEntryModel:
                    return _StealQueryProxy(q)
                return q

            session.query = _wrapped_query
            yield session

    monkeypatch.setattr(task_queue_mod, "get_db_session", _stealing_session)

    claimed = TaskQueue.dequeue()
    assert claimed is not None
    # Must NOT return the stolen q_first; must claim the remaining eligible q_second.
    assert claimed.queue_id == q_second


# ── 4. Empty queue contract ─────────────────────────────────────────────────

def test_empty_queue_returns_none(queue_db):
    assert TaskQueue.dequeue() is None


# ── 5. Non-eligible queue states are never claimed ──────────────────────────

@pytest.mark.parametrize(
    "ineligible_status",
    [
        QueueStatus.DISPATCHED,
        QueueStatus.RUNNING,
        QueueStatus.PAUSED,
        QueueStatus.CANCELLING,
        QueueStatus.CANCELLED,
        QueueStatus.FAILED,
        QueueStatus.COMPLETED,
    ],
)
def test_ineligible_statuses_are_not_claimed(queue_db, ineligible_status):
    _seed_task_and_queue(queue_db, status=ineligible_status)
    assert TaskQueue.dequeue() is None


# ── 6. Database contention error is not treated as a successful claim ───────

def test_operational_error_is_propagated_not_swallowed(queue_db, monkeypatch):
    _seed_task_and_queue(queue_db)

    @contextmanager
    def _locked_session():
        raise sqlite3.OperationalError("database is locked")
        yield  # pragma: no cover

    monkeypatch.setattr(task_queue_mod, "get_db_session", _locked_session)
    # Also avoid sleeping during retries in the unit test.
    monkeypatch.setattr("backend.app.services.database_health.time.sleep", lambda _s: None)

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        TaskQueue.dequeue()


# ── 7. Queue metadata preservation ──────────────────────────────────────────

def test_dequeue_preserves_metadata_priority_retry_count_and_worker(queue_db):
    task_id, queue_id = _seed_task_and_queue(
        queue_db,
        priority=TaskPriority.HIGH.value if isinstance(TaskPriority.HIGH.value, int) else 1,
        required_capabilities=["CODING"],
        retry_count=2,
        worker_ids=("wkr-meta",),
    )

    claimed = TaskQueue.dequeue(worker_capabilities=["CODING"], assigned_worker_id="wkr-meta")
    assert claimed is not None
    assert claimed.queue_id == queue_id
    assert claimed.task_id == task_id
    assert claimed.priority == 1
    assert claimed.retry_count == 2
    assert claimed.required_capabilities == ["CODING"]
    assert claimed.queue_metadata == {"origin": "phase4b1-test"}
    assert claimed.assigned_worker_id == "wkr-meta"
    assert claimed.status == QueueStatus.DISPATCHED
    assert claimed.dispatched_at is not None
