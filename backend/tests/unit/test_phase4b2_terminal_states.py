"""
Phase 4B.2 TDD regression tests for atomic task terminal-state protection
and queue retry-exhaustion synchronization.

Uses a real file-backed SQLite database and separate SQLAlchemy sessions.
"""

from __future__ import annotations

import datetime
import threading
from contextlib import contextmanager
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.app.db.models import Base, QueueEntryModel, TaskModel
from backend.app.models.task import TaskStatus
from backend.app.services import task_queue as task_queue_mod
from backend.app.services import task_service as task_service_mod
from backend.app.services.event_service import EventService
from backend.app.services.task_queue import QueueStatus, TaskQueue
from backend.app.services.task_service import TaskService


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    """Isolated file-backed SQLite DB shared by TaskService and TaskQueue."""
    db_file = tmp_path / "phase4b2.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 10},
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_conn, _conn_record):
        cur = dbapi_conn.cursor()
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

    monkeypatch.setattr(task_service_mod, "get_db_session", _session_cm)
    monkeypatch.setattr(task_queue_mod, "get_db_session", _session_cm)
    monkeypatch.setattr(EventService, "record_event", lambda *a, **kw: None)

    yield SessionLocal
    engine.dispose()


def _seed_task(SessionLocal, status: str = "EXECUTING", final_response: str | None = None, error: str | None = None) -> str:
    task_id = str(uuid4())
    with SessionLocal() as session:
        session.add(
            TaskModel(
                task_id=task_id,
                user_request=f"task-{task_id[:6]}",
                status=status,
                thread_id=task_id,
                final_response=final_response,
                error=error,
            )
        )
        session.commit()
    return task_id


def _seed_queue_entry(
    SessionLocal,
    task_status: str = "RUNNING",
    queue_status: str = QueueStatus.RUNNING,
    retry_count: int = 0,
    retry_limit: int = 3,
    final_response: str | None = None,
    error: str | None = None,
) -> tuple[str, str]:
    task_id = _seed_task(SessionLocal, status=task_status, final_response=final_response, error=error)
    queue_id = f"q-{uuid4().hex[:12]}"
    with SessionLocal() as session:
        session.add(
            QueueEntryModel(
                queue_id=queue_id,
                task_id=task_id,
                priority=2,
                status=queue_status,
                required_capabilities=[],
                retry_count=retry_count,
                retry_limit=retry_limit,
                enqueued_at=datetime.datetime.now(datetime.timezone.utc),
                queue_metadata={},
            )
        )
        session.commit()
    return task_id, queue_id


# ── A. Atomic terminal-state protection ─────────────────────────────────────

def test_terminal_states_cannot_be_overwritten(isolated_db):
    t_done = _seed_task(isolated_db, status="COMPLETED", final_response="original ok")
    t_fail = _seed_task(isolated_db, status="FAILED", error="original err")
    t_cancel = _seed_task(isolated_db, status="CANCELLED")

    assert TaskService.set_error(t_done, "late crash") is False
    assert TaskService.set_final_response(t_done, "conflicting ok") is False
    assert TaskService.update_task_status(t_done, TaskStatus.EXECUTING) is False

    assert TaskService.set_final_response(t_fail, "late ok") is False
    assert TaskService.update_task_status(t_fail, TaskStatus.EXECUTING) is False

    assert TaskService.set_final_response(t_cancel, "late ok") is False
    assert TaskService.set_error(t_cancel, "late err") is False
    assert TaskService.update_task_status(t_cancel, TaskStatus.COMPLETED) is False

    done = TaskService.get_task(t_done)
    fail = TaskService.get_task(t_fail)
    cancel = TaskService.get_task(t_cancel)
    assert done.status == TaskStatus.COMPLETED and done.final_response == "original ok"
    assert fail.status == TaskStatus.FAILED and fail.error == "original err"
    assert cancel.status == TaskStatus.CANCELLED and cancel.final_response is None and cancel.error is None


def test_nonterminal_transitions_and_missing_task(isolated_db):
    t_ok = _seed_task(isolated_db, status="EXECUTING")
    t_err = _seed_task(isolated_db, status="EXECUTING")

    assert TaskService.set_final_response(t_ok, "done") is True
    assert TaskService.set_error(t_err, "boom") is True
    assert TaskService.get_task(t_ok).status == TaskStatus.COMPLETED
    assert TaskService.get_task(t_err).status == TaskStatus.FAILED

    assert TaskService.set_final_response("missing-id", "x") is False
    assert TaskService.set_error("missing-id", "x") is False
    assert TaskService.update_task_status("missing-id", TaskStatus.EXECUTING) is False


# ── B. Concurrent terminal updates ──────────────────────────────────────────

def test_concurrent_terminal_updates_exactly_one_wins(isolated_db):
    task_id = _seed_task(isolated_db, status="EXECUTING")
    barrier = threading.Barrier(2)
    outcomes: dict[str, bool] = {}
    lock = threading.Lock()

    def _complete():
        barrier.wait(timeout=5)
        won = TaskService.set_final_response(task_id, "winner ok")
        with lock:
            outcomes["complete"] = won

    def _fail():
        barrier.wait(timeout=5)
        won = TaskService.set_error(task_id, "winner err")
        with lock:
            outcomes["fail"] = won

    t1 = threading.Thread(target=_complete)
    t2 = threading.Thread(target=_fail)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert sorted(outcomes.values()) == [False, True]
    final = TaskService.get_task(task_id)
    if outcomes["complete"]:
        assert final.status == TaskStatus.COMPLETED and final.final_response == "winner ok" and final.error is None
    else:
        assert final.status == TaskStatus.FAILED and final.error == "winner err" and final.final_response is None


# ── C. Queue retry exhaustion synchronization ───────────────────────────────

def test_requeue_below_and_at_limit_keeps_task_active(isolated_db):
    task_id, _ = _seed_queue_entry(isolated_db, task_status="EXECUTING", retry_count=1, retry_limit=2)
    # retry_count becomes 2 == retry_limit -> still requeued
    assert TaskQueue.requeue(task_id, reason="transient") is True

    with isolated_db() as session:
        entry = session.query(QueueEntryModel).filter_by(task_id=task_id).first()
        task = session.query(TaskModel).filter_by(task_id=task_id).first()
        assert entry.status == QueueStatus.QUEUED
        assert entry.retry_count == 2
        assert task.status == TaskStatus.EXECUTING.value


def test_requeue_exceeding_limit_fails_both_queue_and_task(isolated_db):
    task_id, _ = _seed_queue_entry(isolated_db, task_status="EXECUTING", retry_count=2, retry_limit=2)
    assert TaskQueue.requeue(task_id, reason="lease expired") is False

    with isolated_db() as session:
        entry = session.query(QueueEntryModel).filter_by(task_id=task_id).first()
        task = session.query(TaskModel).filter_by(task_id=task_id).first()
        assert entry.status == QueueStatus.FAILED
        assert task.status == TaskStatus.FAILED.value
        assert "lease expired" in (task.error or "")
        assert task.completed_at is not None


@pytest.mark.parametrize("terminal_status", ["COMPLETED", "CANCELLED"])
def test_requeue_exhaustion_preserves_terminal_task(isolated_db, terminal_status):
    task_id, _ = _seed_queue_entry(
        isolated_db,
        task_status=terminal_status,
        retry_count=3,
        retry_limit=3,
        final_response="saved ok" if terminal_status == "COMPLETED" else None,
    )
    assert TaskQueue.requeue(task_id, reason="stale worker") is False

    with isolated_db() as session:
        entry = session.query(QueueEntryModel).filter_by(task_id=task_id).first()
        task = session.query(TaskModel).filter_by(task_id=task_id).first()
        assert entry.status == QueueStatus.FAILED
        assert task.status == terminal_status
        if terminal_status == "COMPLETED":
            assert task.final_response == "saved ok"
            assert task.error is None


def test_requeue_exhaustion_rollback_on_commit_error(isolated_db, monkeypatch):
    task_id, _ = _seed_queue_entry(isolated_db, task_status="EXECUTING", retry_count=2, retry_limit=2)
    orig_cm = task_queue_mod.get_db_session

    @contextmanager
    def _failing_commit_cm():
        with orig_cm() as session:
            def _boom_commit():
                raise RuntimeError("simulated commit failure")

            session.commit = _boom_commit
            yield session

    monkeypatch.setattr(task_queue_mod, "get_db_session", _failing_commit_cm)

    with pytest.raises(RuntimeError, match="simulated commit failure"):
        TaskQueue.requeue(task_id, reason="boom")

    monkeypatch.setattr(task_queue_mod, "get_db_session", orig_cm)
    with isolated_db() as session:
        entry = session.query(QueueEntryModel).filter_by(task_id=task_id).first()
        task = session.query(TaskModel).filter_by(task_id=task_id).first()
        assert entry.status == QueueStatus.RUNNING
        assert entry.retry_count == 2
        assert task.status == TaskStatus.EXECUTING.value
