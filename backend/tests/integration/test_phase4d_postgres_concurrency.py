"""
Optional PostgreSQL concurrency integration tests for Phase 4C/4D.

Skipped automatically unless AGENTOS_TEST_POSTGRES_URL is set.
Example:
  AGENTOS_TEST_POSTGRES_URL=postgresql://user:pass@localhost:5432/agentos_test \
    pytest backend/tests/integration/test_phase4d_postgres_concurrency.py -v
"""

from __future__ import annotations

import os
import threading
import uuid

import pytest
from sqlalchemy import create_engine, text

PG_URL = os.environ.get("AGENTOS_TEST_POSTGRES_URL")

pytestmark = pytest.mark.skipif(
    not PG_URL,
    reason="AGENTOS_TEST_POSTGRES_URL not set; PostgreSQL runtime locking verification skipped.",
)


def test_postgres_for_update_serializes_competing_row_updates():
    engine = create_engine(PG_URL, pool_size=4)
    table = f"p4d_lock_probe_{uuid.uuid4().hex[:8]}"
    with engine.begin() as conn:
        conn.execute(text(f"CREATE TABLE {table} (id TEXT PRIMARY KEY, status TEXT NOT NULL)"))
        conn.execute(text(f"INSERT INTO {table} (id, status) VALUES ('t1', 'EXECUTING')"))

    entered_lock = threading.Event()
    second_started = threading.Event()
    order = []

    def tx1():
        with engine.begin() as conn:
            conn.execute(text(f"SELECT status FROM {table} WHERE id = 't1' FOR UPDATE")).fetchone()
            entered_lock.set()
            second_started.wait(timeout=5)
            conn.execute(text(f"UPDATE {table} SET status = 'COMPLETED' WHERE id = 't1'"))
            order.append("tx1_commit")

    def tx2():
        entered_lock.wait(timeout=5)
        second_started.set()
        with engine.begin() as conn:
            row = conn.execute(text(f"SELECT status FROM {table} WHERE id = 't1' FOR UPDATE")).fetchone()
            order.append(f"tx2_saw_{row[0]}")

    try:
        t1 = threading.Thread(target=tx1)
        t2 = threading.Thread(target=tx2)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert order == ["tx1_commit", "tx2_saw_COMPLETED"]
    finally:
        with engine.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
        engine.dispose()
