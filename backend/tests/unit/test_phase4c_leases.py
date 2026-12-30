"""
Phase 4C.1 TDD regression tests for database-enforced lease constraints,
monotonic fencing tokens, atomic acquire/renew/release/expire, and fail-closed
verification.

Uses real file-backed SQLite databases and separate SQLAlchemy sessions.
"""

from __future__ import annotations

import datetime
import threading
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.app.db.models import Base, QueueEntryModel, TaskLeaseModel, TaskModel, WorkerModel
from backend.app.services import task_lease as task_lease_mod
from backend.app.services.event_service import EventService
from backend.app.services.task_lease import (
    FencingTokenMismatchError,
    LeaseAcquisitionError,
    LeaseStatus,
    TaskLeaseService,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture()
def lease_db(tmp_path, monkeypatch):
    """Isolated file-backed SQLite DB with Phase 4C.1 constraints."""
    db_file = tmp_path / "phase4c1_leases.db"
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

    monkeypatch.setattr(task_lease_mod, "get_db_session", _session_cm)
    monkeypatch.setattr(EventService, "record_event", lambda *a, **kw: None)

    yield SessionLocal
    engine.dispose()


def _seed_task_and_workers(SessionLocal, worker_ids=("wkr-1", "wkr-2"), with_queue: bool = True, queue_token: int = 0) -> str:
    task_id = str(uuid4())
    with SessionLocal() as session:
        for wid in worker_ids:
            if not session.query(WorkerModel).filter_by(worker_id=wid).first():
                session.add(
                    WorkerModel(
                        worker_id=wid,
                        hostname="test-host",
                        process_id=100,
                        capabilities=["CODING"],
                        status="ONLINE",
                        max_tasks=2,
                    )
                )
        session.add(TaskModel(task_id=task_id, user_request="lease test", status="EXECUTING", thread_id=task_id))
        if with_queue:
            session.add(
                QueueEntryModel(
                    queue_id=f"q-{uuid4().hex[:10]}",
                    task_id=task_id,
                    priority=2,
                    status="QUEUED",
                    required_capabilities=[],
                    current_fencing_token=queue_token,
                    queue_metadata={},
                )
            )
        session.commit()
    return task_id


def _alembic_cfg(db_url: str, monkeypatch=None) -> Config:
    if monkeypatch is not None:
        from backend.app.config.settings import settings
        monkeypatch.setattr(settings, "DATABASE_URL", db_url)
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "backend" / "app" / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


# ── Atomic acquisition & monotonic tokens ───────────────────────────────────

def test_acquire_single_rejects_second_and_reclaims_expired_monotonically(lease_db):
    task_id = _seed_task_and_workers(lease_db)
    l1 = TaskLeaseService.acquire_lease(task_id, "wkr-1", ttl_seconds=60)
    assert l1.fencing_token == 1

    with pytest.raises(LeaseAcquisitionError):
        TaskLeaseService.acquire_lease(task_id, "wkr-2", ttl_seconds=60)

    # Expire l1 via DB timestamp and reclaim as wkr-2
    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)
    with lease_db() as s:
        s.query(TaskLeaseModel).filter_by(lease_id=l1.lease_id).update({"lease_expires_at": past})
        s.commit()

    l2 = TaskLeaseService.acquire_lease(task_id, "wkr-2", ttl_seconds=60)
    assert l2.fencing_token > l1.fencing_token
    with lease_db() as s:
        old = s.query(TaskLeaseModel).filter_by(lease_id=l1.lease_id).first()
        active = s.query(TaskLeaseModel).filter_by(task_id=task_id, status=LeaseStatus.ACTIVE).all()
        assert old.status in (LeaseStatus.EXPIRED, LeaseStatus.REVOKED)
        assert len(active) == 1 and active[0].lease_id == l2.lease_id


def test_concurrent_acquire_exactly_one_winner(lease_db):
    task_id = _seed_task_and_workers(lease_db)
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

    t1 = threading.Thread(target=_attempt, args=("wkr-1",))
    t2 = threading.Thread(target=_attempt, args=("wkr-2",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(wins) == 1 and len(losses) == 1
    with lease_db() as s:
        active = s.query(TaskLeaseModel).filter_by(task_id=task_id, status=LeaseStatus.ACTIVE).all()
        assert len(active) == 1
        assert active[0].lease_id == wins[0].lease_id


def test_token_stays_monotonic_even_after_historical_leases_pruned(lease_db):
    task_id = _seed_task_and_workers(lease_db, queue_token=5)
    lease = TaskLeaseService.acquire_lease(task_id, "wkr-1", ttl_seconds=60)
    assert lease.fencing_token == 6


def test_same_worker_reacquire_increments_and_revokes_previous(lease_db):
    task_id = _seed_task_and_workers(lease_db)
    l1 = TaskLeaseService.acquire_lease(task_id, "wkr-1", ttl_seconds=60)
    l2 = TaskLeaseService.acquire_lease(task_id, "wkr-1", ttl_seconds=60)
    assert l2.fencing_token == l1.fencing_token + 1
    with lease_db() as s:
        assert s.query(TaskLeaseModel).filter_by(lease_id=l1.lease_id).first().status == LeaseStatus.REVOKED


# ── Strict fail-closed fencing verification ─────────────────────────────────

def test_verify_fencing_token_strict_fail_closed(lease_db):
    t_empty = _seed_task_and_workers(lease_db)
    assert TaskLeaseService.verify_fencing_token(t_empty, 0, "wkr-1") is False
    assert TaskLeaseService.verify_fencing_token(t_empty, 1, "wkr-1") is False
    assert TaskLeaseService.verify_fencing_token(t_empty, -1, "wkr-1") is False

    t_active = _seed_task_and_workers(lease_db)
    lease = TaskLeaseService.acquire_lease(t_active, "wkr-1", ttl_seconds=60)
    assert TaskLeaseService.verify_fencing_token(t_active, lease.fencing_token, "wkr-1") is True
    assert TaskLeaseService.verify_fencing_token(t_active, lease.fencing_token, "wkr-2") is False
    assert TaskLeaseService.verify_fencing_token(t_active, lease.fencing_token + 1, "wkr-1") is False

    # Queue counter mismatch must fail closed
    with lease_db() as s:
        s.query(QueueEntryModel).filter_by(task_id=t_active).update({"current_fencing_token": 99})
        s.commit()
    assert TaskLeaseService.verify_fencing_token(t_active, lease.fencing_token, "wkr-1") is False

    # Restore token, then expire timestamp while row is still ACTIVE
    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)
    with lease_db() as s:
        s.query(QueueEntryModel).filter_by(task_id=t_active).update({"current_fencing_token": lease.fencing_token})
        s.query(TaskLeaseModel).filter_by(lease_id=lease.lease_id).update({"lease_expires_at": past})
        s.commit()
    assert TaskLeaseService.verify_fencing_token(t_active, lease.fencing_token, "wkr-1") is False

    # Missing queue row fails closed
    t_no_q = _seed_task_and_workers(lease_db, with_queue=False)
    l_no_q = TaskLeaseService.acquire_lease(t_no_q, "wkr-1", ttl_seconds=60)
    assert TaskLeaseService.verify_fencing_token(t_no_q, l_no_q.fencing_token, "wkr-1") is False


# ── Atomic renewal, release, and expiration ─────────────────────────────────

def test_renew_release_and_expire_are_atomic(lease_db):
    task_id = _seed_task_and_workers(lease_db)
    lease = TaskLeaseService.acquire_lease(task_id, "wkr-1", ttl_seconds=60)

    # Valid renewal increments renew_count
    renewed = TaskLeaseService.renew_lease(lease.lease_id, "wkr-1", lease.fencing_token, ttl_seconds=60, task_id=task_id)
    assert renewed.renew_count == 1

    # Wrong worker / stale token cannot renew
    with pytest.raises((LeaseAcquisitionError, FencingTokenMismatchError)):
        TaskLeaseService.renew_lease(lease.lease_id, "wkr-2", lease.fencing_token, task_id=task_id)
    with pytest.raises((LeaseAcquisitionError, FencingTokenMismatchError)):
        TaskLeaseService.renew_lease(lease.lease_id, "wkr-1", lease.fencing_token + 5, task_id=task_id)

    # Late expiration sweep cannot expire an unexpired renewed lease
    assert TaskLeaseService.expire_lease(lease.lease_id) is False

    # Wrong worker / stale token cannot release
    assert TaskLeaseService.release_lease(lease.lease_id, "wkr-2", lease.fencing_token, task_id=task_id) is False
    assert TaskLeaseService.release_lease(lease.lease_id, "wkr-1", lease.fencing_token + 1, task_id=task_id) is False

    # Valid owner releases once; repeated release returns False
    assert TaskLeaseService.release_lease(lease.lease_id, "wkr-1", lease.fencing_token, task_id=task_id) is True
    assert TaskLeaseService.release_lease(lease.lease_id, "wkr-1", lease.fencing_token, task_id=task_id) is False

    # Released lease cannot be expired or verified
    assert TaskLeaseService.expire_lease(lease.lease_id) is False
    assert TaskLeaseService.verify_fencing_token(task_id, lease.fencing_token, "wkr-1") is False

    # Expired active lease cannot be renewed or released, and can be expired
    l2 = TaskLeaseService.acquire_lease(task_id, "wkr-2", ttl_seconds=60)
    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=10)
    with lease_db() as s:
        s.query(TaskLeaseModel).filter_by(lease_id=l2.lease_id).update({"lease_expires_at": past})
        s.commit()
    with pytest.raises(LeaseAcquisitionError):
        TaskLeaseService.renew_lease(l2.lease_id, "wkr-2", l2.fencing_token, task_id=task_id)
    assert TaskLeaseService.release_lease(l2.lease_id, "wkr-2", l2.fencing_token, task_id=task_id) is False
    assert TaskLeaseService.expire_lease(l2.lease_id) is True


# ── Alembic migration tests ─────────────────────────────────────────────────

def test_migration_upgrade_reconcile_and_downgrade(tmp_path, monkeypatch):
    db_file = tmp_path / "mig_lease_ok.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = _alembic_cfg(db_url, monkeypatch)
    command.upgrade(cfg, "h4c5d6e7f8g9")

    engine = create_engine(db_url)
    now = datetime.datetime.now(datetime.timezone.utc)
    future = now + datetime.timedelta(seconds=60)
    with engine.begin() as conn:
        conn.execute(WorkerModel.__table__.insert().values(worker_id="w1", hostname="h", process_id=1, capabilities=[], status="ONLINE", max_tasks=2, active_tasks=0, last_heartbeat=now, started_at=now, worker_metadata={}))
        conn.execute(TaskModel.__table__.insert().values(task_id="t1", user_request="r", status="EXECUTING", thread_id="t1", created_at=now, current_step=0, total_steps=0, retry_count=0, replan_count=0, task_metadata={}))
        conn.execute(QueueEntryModel.__table__.insert().values(queue_id="q1", task_id="t1", priority=2, status="RUNNING", required_capabilities=[], current_fencing_token=1, enqueued_at=now, retry_count=0, retry_limit=3, queue_metadata={}))
        conn.execute(TaskLeaseModel.__table__.insert().values(lease_id="l1", task_id="t1", worker_id="w1", fencing_token=4, lease_started_at=now, lease_expires_at=future, last_renewed_at=now, status="ACTIVE", renew_count=0))

    command.upgrade(cfg, "i5d6e7f8g9h0")
    indexes = {idx["name"] for idx in inspect(engine).get_indexes("task_leases")}
    assert "uq_task_leases_one_active_per_task" in indexes
    assert "uq_task_leases_task_fencing_token" in indexes

    # Queue counter reconciled upward (1 -> 4), never decreased
    with engine.connect() as conn:
        tok = conn.execute(QueueEntryModel.__table__.select().where(QueueEntryModel.task_id == "t1")).mappings().first()["current_fencing_token"]
        assert tok == 4

    # Downgrade removes only new indexes, preserves lease row
    command.downgrade(cfg, "h4c5d6e7f8g9")
    indexes_after = {idx["name"] for idx in inspect(engine).get_indexes("task_leases")}
    assert "uq_task_leases_one_active_per_task" not in indexes_after
    assert "uq_task_leases_task_fencing_token" not in indexes_after
    with engine.connect() as conn:
        assert conn.execute(TaskLeaseModel.__table__.select()).fetchall()
    engine.dispose()


def test_migration_aborts_on_duplicate_active_or_duplicate_token(tmp_path, monkeypatch):
    now = datetime.datetime.now(datetime.timezone.utc)
    future = now + datetime.timedelta(seconds=60)

    for case in ("dup_active", "dup_token"):
        db_file = tmp_path / f"mig_{case}.db"
        db_url = f"sqlite:///{db_file.as_posix()}"
        cfg = _alembic_cfg(db_url, monkeypatch)
        command.upgrade(cfg, "h4c5d6e7f8g9")
        engine = create_engine(db_url)
        with engine.begin() as conn:
            conn.execute(WorkerModel.__table__.insert().values(worker_id="w1", hostname="h", process_id=1, capabilities=[], status="ONLINE", max_tasks=2, active_tasks=0, last_heartbeat=now, started_at=now, worker_metadata={}))
            conn.execute(TaskModel.__table__.insert().values(task_id="t1", user_request="r", status="EXECUTING", thread_id="t1", created_at=now, current_step=0, total_steps=0, retry_count=0, replan_count=0, task_metadata={}))
            if case == "dup_active":
                conn.execute(TaskLeaseModel.__table__.insert().values(lease_id="l1", task_id="t1", worker_id="w1", fencing_token=1, lease_started_at=now, lease_expires_at=future, last_renewed_at=now, status="ACTIVE", renew_count=0))
                conn.execute(TaskLeaseModel.__table__.insert().values(lease_id="l2", task_id="t1", worker_id="w1", fencing_token=2, lease_started_at=now, lease_expires_at=future, last_renewed_at=now, status="ACTIVE", renew_count=0))
            else:
                conn.execute(TaskLeaseModel.__table__.insert().values(lease_id="l1", task_id="t1", worker_id="w1", fencing_token=1, lease_started_at=now, lease_expires_at=future, last_renewed_at=now, status="RELEASED", renew_count=0))
                conn.execute(TaskLeaseModel.__table__.insert().values(lease_id="l2", task_id="t1", worker_id="w1", fencing_token=1, lease_started_at=now, lease_expires_at=future, last_renewed_at=now, status="ACTIVE", renew_count=0))
        with pytest.raises(RuntimeError):
            command.upgrade(cfg, "i5d6e7f8g9h0")
        engine.dispose()
