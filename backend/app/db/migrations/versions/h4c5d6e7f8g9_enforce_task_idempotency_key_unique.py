"""Stage 2: re-backfill transition rows and enforce unique tasks.idempotency_key.

Deployment order: drain old writers that do not dual-write tasks.idempotency_key
before running this migration.
"""
from __future__ import annotations

from collections import defaultdict
import json

from alembic import op
import sqlalchemy as sa

revision = "h4c5d6e7f8g9"
down_revision = "g3b4c5d6e7f8"
branch_labels = None
depends_on = None


# Deliberate application-level limit to keep indexed values comfortably below
# PostgreSQL's B-tree index entry size limit (~2,704 bytes on an 8 KiB page).
MAX_IDEMPOTENCY_KEY_BYTES = 512


def _extract_key(meta, task_id: str) -> str | None:
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            return None
    if not isinstance(meta, dict):
        return None
    if "idempotency_key" not in meta:
        return None
    value = meta.get("idempotency_key")
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise RuntimeError(
            f"Cannot enforce unique tasks.idempotency_key: non-string metadata key on task {task_id!r}"
        )
    return value


def upgrade() -> None:
    conn = op.get_bind()
    tasks = sa.table(
        "tasks",
        sa.column("task_id", sa.String()),
        sa.column("task_metadata", sa.JSON()),
        sa.column("idempotency_key", sa.Text()),
    )

    rows = conn.execute(
        sa.select(tasks.c.task_id, tasks.c.idempotency_key, tasks.c.task_metadata)
    ).fetchall()
    by_key: dict[str, list[str]] = defaultdict(list)
    to_backfill: list[tuple[str, str]] = []
    mismatches: list[tuple[str, str, str]] = []
    oversized: list[tuple[str, int]] = []
    for task_id, col_key, meta in rows:
        meta_key = _extract_key(meta, task_id)
        has_col_key = isinstance(col_key, str) and bool(col_key)
        if has_col_key and meta_key is not None and col_key != meta_key:
            mismatches.append((task_id, col_key[:64], meta_key[:64]))
            continue
        effective_key = col_key if has_col_key else meta_key
        if effective_key is not None:
            byte_len = len(effective_key.encode("utf-8"))
            if byte_len > MAX_IDEMPOTENCY_KEY_BYTES:
                oversized.append((task_id, byte_len))
                continue
            by_key[effective_key].append(task_id)
            if not has_col_key and meta_key is not None:
                to_backfill.append((task_id, meta_key))

    if mismatches:
        raise RuntimeError(
            "Cannot enforce unique tasks.idempotency_key: column/metadata mismatch on tasks: "
            f"{mismatches}"
        )

    if oversized:
        raise RuntimeError(
            f"Cannot enforce unique tasks.idempotency_key: keys exceed {MAX_IDEMPOTENCY_KEY_BYTES} "
            f"UTF-8 bytes on tasks: {oversized}"
        )

    duplicates = {k: ids for k, ids in by_key.items() if len(ids) > 1}
    if duplicates:
        raise RuntimeError(
            f"Cannot enforce unique tasks.idempotency_key: duplicate keys found: {duplicates}"
        )

    for task_id, key in to_backfill:
        conn.execute(
            tasks.update()
            .where(tasks.c.task_id == task_id)
            .values(idempotency_key=key)
        )

    op.create_index("uq_tasks_idempotency_key", "tasks", ["idempotency_key"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_tasks_idempotency_key", table_name="tasks")
