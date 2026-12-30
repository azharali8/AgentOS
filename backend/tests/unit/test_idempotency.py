"""
AgentOS Phase 2 — Idempotency Unit Tests
"""

import pytest
from backend.app.db.database import get_db_session
from backend.app.db.models import TaskModel, ApprovalModel, ExecutionModel, EventModel
from backend.app.models.task import TaskRequest, TaskStatus
from backend.app.services.task_service import TaskService


@pytest.fixture(autouse=True)
def clean_db():
    with get_db_session() as session:
        session.query(EventModel).delete()
        session.query(ExecutionModel).delete()
        session.query(ApprovalModel).delete()
        session.query(TaskModel).delete()
    yield
    with get_db_session() as session:
        session.query(EventModel).delete()
        session.query(ExecutionModel).delete()
        session.query(ApprovalModel).delete()
        session.query(TaskModel).delete()


def test_idempotent_task_creation_same_request():
    req = TaskRequest(instruction="Perform idempotent action")
    key = "unique-key-12345"

    task1 = TaskService.create_task(req, idempotency_key=key)
    task2 = TaskService.create_task(req, idempotency_key=key)

    assert task1.task_id == task2.task_id
    assert task1.user_request == task2.user_request


def test_idempotent_task_creation_different_request_fails():
    req1 = TaskRequest(instruction="Action A")
    req2 = TaskRequest(instruction="Action B")
    key = "unique-key-conflict"

    TaskService.create_task(req1, idempotency_key=key)

    with pytest.raises(ValueError, match="Idempotency key mismatch"):
        TaskService.create_task(req2, idempotency_key=key)


def test_create_task_with_status_distinguishes_create_and_reuse():
    req = TaskRequest(instruction="Track creation flag")
    key = "unique-status-key-1"

    task1, created1 = TaskService.create_task_with_status(req, idempotency_key=key)
    task2, created2 = TaskService.create_task_with_status(req, idempotency_key=key)

    assert created1 is True
    assert created2 is False
    assert task1.task_id == task2.task_id

    with get_db_session() as session:
        count = session.query(TaskModel).filter(TaskModel.user_request == "Track creation flag").count()
        assert count == 1


def test_dedicated_column_and_metadata_dual_write():
    req = TaskRequest(instruction="Dual write check")
    key = "dual-write-key-1"

    task, created = TaskService.create_task_with_status(req, idempotency_key=key)
    assert created is True

    with get_db_session() as session:
        row = session.get(TaskModel, task.task_id)
        assert row.idempotency_key == key
        assert (row.task_metadata or {}).get("idempotency_key") == key


def test_legacy_metadata_only_row_is_still_discovered():
    import uuid
    legacy_id = str(uuid.uuid4())
    key = "legacy-meta-only-key"
    with get_db_session() as session:
        session.add(TaskModel(
            task_id=legacy_id,
            user_request="Legacy metadata task",
            status=TaskStatus.PENDING.value,
            thread_id=legacy_id,
            idempotency_key=None,
            task_metadata={"idempotency_key": key},
        ))

    task, created = TaskService.create_task_with_status(
        TaskRequest(instruction="Legacy metadata task"),
        idempotency_key=key,
    )
    assert created is False
    assert task.task_id == legacy_id


def test_multiple_null_and_empty_keys_are_distinct():
    t1, c1 = TaskService.create_task_with_status(TaskRequest(instruction="Null 1"), idempotency_key=None)
    t2, c2 = TaskService.create_task_with_status(TaskRequest(instruction="Null 2"), idempotency_key=None)
    t3, c3 = TaskService.create_task_with_status(TaskRequest(instruction="Empty 1"), idempotency_key="")
    t4, c4 = TaskService.create_task_with_status(TaskRequest(instruction="Empty 2"), idempotency_key="")

    assert (c1, c2, c3, c4) == (True, True, True, True)
    assert len({t1.task_id, t2.task_id, t3.task_id, t4.task_id}) == 4
    with get_db_session() as session:
        for tid in (t1.task_id, t2.task_id, t3.task_id, t4.task_id):
            assert session.get(TaskModel, tid).idempotency_key is None


def test_whitespace_key_is_preserved_not_silently_stripped():
    ws_key = "   "
    t1, c1 = TaskService.create_task_with_status(TaskRequest(instruction="WS task"), idempotency_key=ws_key)
    t2, c2 = TaskService.create_task_with_status(TaskRequest(instruction="WS task"), idempotency_key=ws_key)

    assert c1 is True
    assert c2 is False
    assert t1.task_id == t2.task_id
    with get_db_session() as session:
        assert session.get(TaskModel, t1.task_id).idempotency_key == ws_key


def test_create_task_and_agent_service_share_idempotency():
    from unittest.mock import patch
    from backend.app.services.agent_service import AgentService

    key = "agent-shared-key-1"
    req = TaskRequest(instruction="Agent idempotent task")
    with patch("backend.app.services.agent_service.threading.Thread"):
        t1 = AgentService.invoke_workflow(req, idempotency_key=key)
        t2 = AgentService.invoke_workflow(req, idempotency_key=key)
        t3, created3 = TaskService.create_task_with_status(req, idempotency_key=key)

    assert t1.task_id == t2.task_id == t3.task_id
    assert created3 is False


def test_integrity_error_recovery_returns_winning_task(monkeypatch):
    from sqlalchemy.exc import IntegrityError

    key = "integrity-recover-key"
    req = TaskRequest(instruction="Concurrent winner task")
    winner, _ = TaskService.create_task_with_status(req, idempotency_key=key)

    real_query = TaskModel.__table__
    assert real_query is not None

    # Force the pre-insert lookup to miss once so the insert hits the DB UNIQUE constraint.
    first_lookup_skipped = {"done": False}
    from backend.app.db import database as db_mod
    real_get_db_session = db_mod.get_db_session
    from contextlib import contextmanager

    @contextmanager
    def _miss_first_lookup():
        with real_get_db_session() as session:
            orig_query = session.query

            class _MissOnceQuery:
                def __init__(self, q):
                    self._q = q

                def filter_by(self, **kw):
                    self._q = self._q.filter_by(**kw)
                    return self

                def filter(self, *a, **kw):
                    self._q = self._q.filter(*a, **kw)
                    return self

                def first(self):
                    if not first_lookup_skipped["done"]:
                        first_lookup_skipped["done"] = True
                        return None
                    return self._q.first()

                def all(self):
                    return self._q.all()

            session.query = lambda model: _MissOnceQuery(orig_query(model)) if model is TaskModel else orig_query(model)
            yield session

    monkeypatch.setattr(db_mod, "get_db_session", _miss_first_lookup)
    monkeypatch.setattr("backend.app.services.task_service.get_db_session", _miss_first_lookup)

    recovered, created = TaskService.create_task_with_status(req, idempotency_key=key)
    assert created is False
    assert recovered.task_id == winner.task_id

    # Different instruction on the losing path raises ValueError cleanly
    first_lookup_skipped["done"] = False
    with pytest.raises(ValueError, match="Idempotency key mismatch"):
        TaskService.create_task_with_status(TaskRequest(instruction="Other instruction"), idempotency_key=key)


def test_unrelated_integrity_error_is_reraised(monkeypatch):
    from sqlalchemy.exc import IntegrityError

    orig_create = TaskService.create_task_with_status
    assert orig_create is not None

    from backend.app.db import database as db_mod
    real_get_db_session = db_mod.get_db_session
    from contextlib import contextmanager

    @contextmanager
    def _boom_commit():
        with real_get_db_session() as session:
            def _raise_integrity():
                raise IntegrityError("INSERT", {}, Exception("unrelated constraint"))
            session.commit = _raise_integrity
            yield session

    monkeypatch.setattr("backend.app.services.task_service.get_db_session", _boom_commit)
    with pytest.raises(IntegrityError, match="unrelated constraint"):
        TaskService.create_task_with_status(TaskRequest(instruction="No matching row"), idempotency_key="no-winner-key")


def test_concurrent_same_process_creation_persists_exactly_one_row():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    key = "concurrent-thread-key-1"
    req = TaskRequest(instruction="Concurrent creation")
    workers = 6
    barrier = Barrier(workers)

    def _create(_):
        barrier.wait()
        return TaskService.create_task_with_status(req, idempotency_key=key)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_create, range(workers)))

    created_flags = [created for _, created in results]
    task_ids = {task.task_id for task, _ in results}

    assert created_flags.count(True) == 1
    assert created_flags.count(False) == workers - 1
    assert len(task_ids) == 1
    with get_db_session() as session:
        assert session.query(TaskModel).filter(TaskModel.idempotency_key == key).count() == 1


def test_idempotency_key_length_limit_ascii_and_multibyte():
    # ASCII exactly at 512 bytes succeeds
    max_ascii = "a" * 512
    t_ok, c_ok = TaskService.create_task_with_status(TaskRequest(instruction="Max ASCII"), idempotency_key=max_ascii)
    assert c_ok is True
    with get_db_session() as session:
        assert session.get(TaskModel, t_ok.task_id).idempotency_key == max_ascii

    # ASCII at 513 bytes rejected
    with pytest.raises(ValueError, match="512"):
        TaskService.create_task_with_status(TaskRequest(instruction="Too long ASCII"), idempotency_key="a" * 513)
    with pytest.raises(ValueError, match="512"):
        TaskService.create_task(TaskRequest(instruction="Too long ASCII 2"), idempotency_key="a" * 513)

    # Multibyte UTF-8: "é" is 2 bytes; 256 chars == 512 bytes succeeds
    max_mb = "é" * 256
    assert len(max_mb.encode("utf-8")) == 512
    t_mb, c_mb = TaskService.create_task_with_status(TaskRequest(instruction="Max MB"), idempotency_key=max_mb)
    assert c_mb is True
    assert t_mb.task_id is not None

    # 257 "é" chars == 514 bytes (fewer than 512 chars, exceeds 512 UTF-8 bytes) rejected
    over_mb = "é" * 257
    assert len(over_mb) < 512 and len(over_mb.encode("utf-8")) > 512
    with pytest.raises(ValueError, match="512"):
        TaskService.create_task_with_status(TaskRequest(instruction="Too long MB"), idempotency_key=over_mb)


def test_agent_http_endpoints_reject_oversized_idempotency_key():
    from fastapi.testclient import TestClient
    from backend.app.main import app

    client = TestClient(app)
    oversized = "x" * 513

    for path in ("/api/agent/run", "/api/agent/run/sync"):
        resp = client.post(
            path,
            json={"instruction": "Should be rejected"},
            headers={"Idempotency-Key": oversized},
        )
        assert resp.status_code == 400, f"{path} returned {resp.status_code}: {resp.text}"
        assert "512" in resp.json()["detail"]
