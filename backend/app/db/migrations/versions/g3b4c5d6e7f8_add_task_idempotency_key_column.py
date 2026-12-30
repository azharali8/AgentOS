"""Stage 1: add nullable tasks.idempotency_key column and backfill from task_metadata.

Does NOT enforce uniqueness yet so existing writers can be drained safely before
Stage 2 (h4c5d6e7f8g9) creates the unique index.
"""
from __future__ import annotations

from collections import defaultdict
import json

from alembic import op
import sqlalchemy as sa

revision = "g3b4c5d6e7f8"
down_revision = "f2a3b4c5d6e7"
branch_labels = None
depends_on = None


def _extract_key(meta) -> str | None:
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            return None
    if not isinstance(meta, dict):
        return None
    value = meta.get("idempotency_key")
    if isinstance(value, str) and value:
        return value
    return None


def upgrade() -> None:
    conn = op.get_bind()
    tasks = sa.table(
        "tasks",
        sa.column("task_id", sa.String()),
        sa.column("task_metadata", sa.JSON()),
        sa.column("idempotency_key", sa.Text()),
    )

    # Pre-check historical metadata for duplicate non-empty keys before altering schema.
    rows = conn.execute(sa.select(tasks.c.task_id, tasks.c.task_metadata)).fetchall()
    by_key: dict[str, list[str]] = defaultdict(list)
    backfill: list[tuple[str, str]] = []
    for task_id, meta in rows:
        key = _extract_key(meta)
        if key is not None:
            by_key[key].append(task_id)
            backfill.append((task_id, key))

    duplicates = {k: ids for k, ids in by_key.items() if len(ids) > 1}
    if duplicates:
        raise RuntimeError(
            f"Cannot migrate tasks.idempotency_key: duplicate historical keys found: {duplicates}"
        )

    with op.batch_alter_table("tasks") as batch_op:
        batch_op.add_column(sa.Column("idempotency_key", sa.Text(), nullable=True))

    for task_id, key in backfill:
        conn.execute(
            tasks.update()
            .where(tasks.c.task_id == task_id)
            .values(idempotency_key=key)
        )


def downgrade() -> None:
    with op.batch_alter_table("tasks") as batch_op:
        batch_op.drop_column("idempotency_key")
