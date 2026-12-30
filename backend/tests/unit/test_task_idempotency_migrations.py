"""
Tests for the two-stage task idempotency Alembic migrations:
- Stage 1 (g3b4c5d6e7f8): expand nullable column, backfill, abort on duplicates, downgrade
- Stage 2 (h4c5d6e7f8g9): re-backfill transition rows, abort on duplicates, create unique index, downgrade
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from backend.app.config.settings import PROJECT_ROOT


def _alembic_cfg(db_path: Path, monkeypatch) -> Config:
    url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    import backend.app.config.settings as settings_mod
    monkeypatch.setattr(settings_mod.settings, "DATABASE_URL", url)
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "backend" / "app" / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _insert_legacy_task(db_path: Path, task_id: str, instruction: str, meta: dict | None) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, user_request, status, created_at, current_step, total_steps, retry_count, replan_count, task_metadata) "
            "VALUES (?, ?, 'PENDING', '2026-12-30 00:00:00', 0, 0, 0, 0, ?)",
            (task_id, instruction, json.dumps(meta) if meta is not None else None),
        )
        conn.commit()
    finally:
        conn.close()


def test_stage1_and_stage2_upgrade_backfill_and_downgrade(tmp_path, monkeypatch):
    db_path = tmp_path / "mig_ok.db"
    cfg = _alembic_cfg(db_path, monkeypatch)

    command.upgrade(cfg, "f2a3b4c5d6e7")
    _insert_legacy_task(db_path, "t-with-key", "Has key", {"idempotency_key": "k-1", "extra": 1})
    _insert_legacy_task(db_path, "t-empty", "Empty key", {"idempotency_key": ""})
    _insert_legacy_task(db_path, "t-null", "Null key", {"idempotency_key": None})
    _insert_legacy_task(db_path, "t-none", "No key", None)

    # Stage 1: adds column + backfills, NO unique index yet
    command.upgrade(cfg, "g3b4c5d6e7f8")
    conn = sqlite3.connect(db_path)
    try:
        rows = dict(conn.execute("SELECT task_id, idempotency_key FROM tasks").fetchall())
        assert rows == {"t-with-key": "k-1", "t-empty": None, "t-null": None, "t-none": None}
        # Metadata preserved
        meta = json.loads(conn.execute("SELECT task_metadata FROM tasks WHERE task_id='t-with-key'").fetchone()[0])
        assert meta == {"idempotency_key": "k-1", "extra": 1}
        indexes = {r[1] for r in conn.execute("PRAGMA index_list('tasks')").fetchall()}
        assert "uq_tasks_idempotency_key" not in indexes
    finally:
        conn.close()

    # Transition write by an old worker (metadata only)
    _insert_legacy_task(db_path, "t-transition", "Old writer", {"idempotency_key": "k-transition"})

    # Stage 2: re-backfills transition row + creates unique index
    command.upgrade(cfg, "h4c5d6e7f8g9")
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT idempotency_key FROM tasks WHERE task_id='t-transition'").fetchone()[0] == "k-transition"
        indexes = {r[1]: r[2] for r in conn.execute("PRAGMA index_list('tasks')").fetchall()}
        assert indexes.get("uq_tasks_idempotency_key") == 1  # unique=1
    finally:
        conn.close()

    # Stage 2 downgrade drops unique index, keeps column + metadata
    command.downgrade(cfg, "g3b4c5d6e7f8")
    conn = sqlite3.connect(db_path)
    try:
        indexes = {r[1] for r in conn.execute("PRAGMA index_list('tasks')").fetchall()}
        assert "uq_tasks_idempotency_key" not in indexes
        cols = {r[1] for r in conn.execute("PRAGMA table_info('tasks')").fetchall()}
        assert "idempotency_key" in cols
    finally:
        conn.close()

    # Stage 1 downgrade drops column, keeps metadata
    command.downgrade(cfg, "f2a3b4c5d6e7")
    conn = sqlite3.connect(db_path)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info('tasks')").fetchall()}
        assert "idempotency_key" not in cols
        meta = json.loads(conn.execute("SELECT task_metadata FROM tasks WHERE task_id='t-with-key'").fetchone()[0])
        assert meta["idempotency_key"] == "k-1"
    finally:
        conn.close()


def test_stage1_aborts_on_duplicate_historical_keys(tmp_path, monkeypatch):
    db_path = tmp_path / "mig_dup1.db"
    cfg = _alembic_cfg(db_path, monkeypatch)
    command.upgrade(cfg, "f2a3b4c5d6e7")
    _insert_legacy_task(db_path, "dup-1", "A", {"idempotency_key": "same-key"})
    _insert_legacy_task(db_path, "dup-2", "B", {"idempotency_key": "same-key"})

    with pytest.raises(RuntimeError, match="same-key"):
        command.upgrade(cfg, "g3b4c5d6e7f8")


def test_stage2_aborts_on_duplicate_transition_keys(tmp_path, monkeypatch):
    db_path = tmp_path / "mig_dup2.db"
    cfg = _alembic_cfg(db_path, monkeypatch)
    command.upgrade(cfg, "g3b4c5d6e7f8")
    _insert_legacy_task(db_path, "t1", "A", {"idempotency_key": "dup-trans"})
    # Simulate a second old-writer row during transition before Stage 2
    _insert_legacy_task(db_path, "t2", "B", {"idempotency_key": "dup-trans"})

    with pytest.raises(RuntimeError, match="dup-trans"):
        command.upgrade(cfg, "h4c5d6e7f8g9")


def test_stage2_aborts_on_column_metadata_mismatch(tmp_path, monkeypatch):
    db_path = tmp_path / "mig_mismatch.db"
    cfg = _alembic_cfg(db_path, monkeypatch)
    command.upgrade(cfg, "g3b4c5d6e7f8")

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, user_request, status, created_at, current_step, total_steps, retry_count, replan_count, idempotency_key, task_metadata) "
            "VALUES (?, ?, 'PENDING', '2026-12-30 00:00:00', 0, 0, 0, 0, ?, ?)",
            ("t-mismatch", "Conflict", "col-key", json.dumps({"idempotency_key": "meta-key"})),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(RuntimeError, match="t-mismatch"):
        command.upgrade(cfg, "h4c5d6e7f8g9")

    # Original record preserved untouched and unique index not created
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT idempotency_key, task_metadata FROM tasks WHERE task_id='t-mismatch'").fetchone()
        assert row[0] == "col-key"
        assert json.loads(row[1])["idempotency_key"] == "meta-key"
        indexes = {r[1] for r in conn.execute("PRAGMA index_list('tasks')").fetchall()}
        assert "uq_tasks_idempotency_key" not in indexes
    finally:
        conn.close()


def test_stage2_allows_matching_column_and_metadata_key(tmp_path, monkeypatch):
    db_path = tmp_path / "mig_match.db"
    cfg = _alembic_cfg(db_path, monkeypatch)
    command.upgrade(cfg, "g3b4c5d6e7f8")

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, user_request, status, created_at, current_step, total_steps, retry_count, replan_count, idempotency_key, task_metadata) "
            "VALUES (?, ?, 'PENDING', '2026-12-30 00:00:00', 0, 0, 0, 0, ?, ?)",
            ("t-match", "Match", "same-key", json.dumps({"idempotency_key": "same-key"})),
        )
        conn.commit()
    finally:
        conn.close()

    command.upgrade(cfg, "h4c5d6e7f8g9")
    conn = sqlite3.connect(db_path)
    try:
        indexes = {r[1]: r[2] for r in conn.execute("PRAGMA index_list('tasks')").fetchall()}
        assert indexes.get("uq_tasks_idempotency_key") == 1
    finally:
        conn.close()


def test_stage2_aborts_on_oversized_historical_key(tmp_path, monkeypatch):
    db_path = tmp_path / "mig_oversized.db"
    cfg = _alembic_cfg(db_path, monkeypatch)
    command.upgrade(cfg, "g3b4c5d6e7f8")

    oversized = "k" * 513
    _insert_legacy_task(db_path, "t-too-long", "Oversized", {"idempotency_key": oversized})

    with pytest.raises(RuntimeError, match="t-too-long"):
        command.upgrade(cfg, "h4c5d6e7f8g9")

    conn = sqlite3.connect(db_path)
    try:
        indexes = {r[1] for r in conn.execute("PRAGMA index_list('tasks')").fetchall()}
        assert "uq_tasks_idempotency_key" not in indexes
    finally:
        conn.close()


def test_stage2_unique_index_rejects_duplicate_insert_on_migrated_db(tmp_path, monkeypatch):
    db_path = tmp_path / "mig_unique_enforce.db"
    cfg = _alembic_cfg(db_path, monkeypatch)

    command.upgrade(cfg, "f2a3b4c5d6e7")
    command.upgrade(cfg, "g3b4c5d6e7f8")
    command.upgrade(cfg, "h4c5d6e7f8g9")

    conn = sqlite3.connect(db_path)
    try:
        indexes = {r[1]: r[2] for r in conn.execute("PRAGMA index_list('tasks')").fetchall()}
        assert indexes.get("uq_tasks_idempotency_key") == 1

        conn.execute(
            "INSERT INTO tasks (task_id, user_request, status, created_at, current_step, total_steps, retry_count, replan_count, idempotency_key, task_metadata) "
            "VALUES (?, ?, 'PENDING', '2026-12-30 00:00:00', 0, 0, 0, 0, ?, ?)",
            ("t-orig", "Original", "unique-mig-key", json.dumps({"idempotency_key": "unique-mig-key"})),
        )
        conn.commit()

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO tasks (task_id, user_request, status, created_at, current_step, total_steps, retry_count, replan_count, idempotency_key, task_metadata) "
                "VALUES (?, ?, 'PENDING', '2026-12-30 00:00:00', 0, 0, 0, 0, ?, ?)",
                ("t-dup", "Duplicate", "unique-mig-key", json.dumps({"idempotency_key": "unique-mig-key"})),
            )
        conn.rollback()

        rows = conn.execute("SELECT task_id, user_request FROM tasks").fetchall()
        assert rows == [("t-orig", "Original")]
    finally:
        conn.close()
