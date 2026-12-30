"""
Phase 4C.5 TDD regression tests verifying TaskQueue.requeue() updates TaskModel
BEFORE TaskQueue/QueueEntryModel under SQLAlchemy autoflush=True, eliminating
the lock-order inversion against TaskLeaseService.acquire_lease().
"""

from __future__ import annotations

import datetime
from contextlib import contextmanager
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.app.db.models import Base, QueueEntryModel, TaskModel
from backend.app.models.task import TaskStatus
from backend.app.services import task_queue as task_queue_mod
from backend.app.services.event_service import EventService
from backend.app.services.task_queue import QueueStatus, TaskQueue


@pytest.fixture()
def autoflush_db(tmp_path, monkeypatch):
    db_file = tmp_path / "phase4c5.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 10},
        future=True,
    )
    sql_log: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record_sql(_conn, _cursor, statement, _params, _ctx, _executemany):
        stmt = statement.strip().upper()
        if stmt.startswith("UPDATE "):
            sql_log.append(stmt)

    Base.metadata.create_all(engine)
    # Explicitly use autoflush=True (SQLAlchemy default) to catch premature queue flushes.
    SessionLocal = sessionmaker(bind=engine, autoflush=True, autocommit=False)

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

    monkeypatch.setattr(task_queue_mod, "get_db_session", _session_cm)
    monkeypatch.setattr(EventService, "record_event", lambda *a, **kw: None)

    yield SessionLocal, sql_log
    engine.dispose()


def _seed(SessionLocal, task_status="EXECUTING", retry_count=2, retry_limit=2, final_response=None) -> str:
    task_id = str(uuid4())
    with SessionLocal() as s:
        s.add(
            TaskModel(
                task_id=task_id,
                user_request="requeue lock order",
                status=task_status,
                thread_id=task_id,
                final_response=final_response,
            )
        )
        s.add(
            QueueEntryModel(
                queue_id=f"q-{uuid4().hex[:10]}",
                task_id=task_id,
                priority=2,
                status=QueueStatus.RUNNING,
                required_capabilities=[],
                retry_count=retry_count,
                retry_limit=retry_limit,
                enqueued_at=datetime.datetime.now(datetime.timezone.utc),
                queue_metadata={},
            )
        )
        s.commit()
    return task_id


def test_requeue_exhaustion_updates_tasks_before_task_queue_with_autoflush(autoflush_db):
    SessionLocal, sql_log = autoflush_db
    task_id = _seed(SessionLocal, task_status="EXECUTING", retry_count=2, retry_limit=2)
    sql_log.clear()

    assert TaskQueue.requeue(task_id, reason="lease expired") is False

    assert len(sql_log) == 2
    assert sql_log[0].startswith("UPDATE TASKS "), f"Expected UPDATE tasks first, got: {sql_log}"
    assert sql_log[1].startswith("UPDATE TASK_QUEUE "), f"Expected UPDATE task_queue second, got: {sql_log}"

    with SessionLocal() as s:
        t = s.query(TaskModel).filter_by(task_id=task_id).first()
        q = s.query(QueueEntryModel).filter_by(task_id=task_id).first()
        assert t.status == TaskStatus.FAILED.value
        assert q.status == QueueStatus.FAILED
        assert q.retry_count == 3


def test_requeue_exhaustion_preserves_terminal_task_and_keeps_lock_order(autoflush_db):
    SessionLocal, sql_log = autoflush_db
    task_id = _seed(SessionLocal, task_status="COMPLETED", retry_count=2, retry_limit=2, final_response="ok")
    sql_log.clear()

    assert TaskQueue.requeue(task_id, reason="stale") is False
    assert sql_log[0].startswith("UPDATE TASKS ")
    assert sql_log[1].startswith("UPDATE TASK_QUEUE ")

    with SessionLocal() as s:
        t = s.query(TaskModel).filter_by(task_id=task_id).first()
        q = s.query(QueueEntryModel).filter_by(task_id=task_id).first()
        assert t.status == TaskStatus.COMPLETED.value and t.final_response == "ok"
        assert q.status == QueueStatus.FAILED and q.retry_count == 3


def test_requeue_exhaustion_rolls_back_both_if_commit_fails(autoflush_db, monkeypatch):
    SessionLocal, _ = autoflush_db
    task_id = _seed(SessionLocal, task_status="EXECUTING", retry_count=2, retry_limit=2)
    orig_cm = task_queue_mod.get_db_session

    @contextmanager
    def _boom_commit_cm():
        with orig_cm() as session:
            def _boom():
                raise RuntimeError("commit failed")
            session.commit = _boom
            yield session

    monkeypatch.setattr(task_queue_mod, "get_db_session", _boom_commit_cm)
    with pytest.raises(RuntimeError, match="commit failed"):
        TaskQueue.requeue(task_id, reason="boom")

    monkeypatch.setattr(task_queue_mod, "get_db_session", orig_cm)
    with SessionLocal() as s:
        t = s.query(TaskModel).filter_by(task_id=task_id).first()
        q = s.query(QueueEntryModel).filter_by(task_id=task_id).first()
        assert t.status == TaskStatus.EXECUTING.value
        assert q.status == QueueStatus.RUNNING
        assert q.retry_count == 2


def test_requeue_below_limit_only_updates_queue_and_keeps_task_active(autoflush_db):
    SessionLocal, sql_log = autoflush_db
    task_id = _seed(SessionLocal, task_status="EXECUTING", retry_count=1, retry_limit=2)
    sql_log.clear()

    assert TaskQueue.requeue(task_id, reason="transient") is True
    assert len(sql_log) == 1 and sql_log[0].startswith("UPDATE TASK_QUEUE ")

    with SessionLocal() as s:
        assert s.query(TaskModel).filter_by(task_id=task_id).first().status == TaskStatus.EXECUTING.value
        q = s.query(QueueEntryModel).filter_by(task_id=task_id).first()
        assert q.status == QueueStatus.QUEUED and q.retry_count == 2
