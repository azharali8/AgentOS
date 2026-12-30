"""Phase 4C.1: enforce one active lease per task and unique (task_id, fencing_token)."""
from __future__ import annotations

from collections import defaultdict

from alembic import op
import sqlalchemy as sa

revision = "i5d6e7f8g9h0"
down_revision = "h4c5d6e7f8g9"
branch_labels = None
depends_on = None

ACTIVE_INDEX = "uq_task_leases_one_active_per_task"
TOKEN_INDEX = "uq_task_leases_task_fencing_token"


def upgrade() -> None:
    conn = op.get_bind()
    task_leases = sa.table(
        "task_leases",
        sa.column("lease_id", sa.String()),
        sa.column("task_id", sa.String()),
        sa.column("fencing_token", sa.Integer()),
        sa.column("status", sa.String()),
    )
    task_queue = sa.table(
        "task_queue",
        sa.column("task_id", sa.String()),
        sa.column("current_fencing_token", sa.Integer()),
    )

    rows = conn.execute(
        sa.select(
            task_leases.c.lease_id,
            task_leases.c.task_id,
            task_leases.c.fencing_token,
            task_leases.c.status,
        )
    ).fetchall()

    active_by_task: dict[str, list[str]] = defaultdict(list)
    by_task_token: dict[tuple[str, int], list[str]] = defaultdict(list)
    max_token_by_task: dict[str, int] = {}

    for lease_id, task_id, fencing_token, status in rows:
        if status == "ACTIVE":
            active_by_task[task_id].append(lease_id)
        by_task_token[(task_id, fencing_token)].append(lease_id)
        prev = max_token_by_task.get(task_id, 0)
        if fencing_token > prev:
            max_token_by_task[task_id] = fencing_token

    dup_active = {tid: lids for tid, lids in active_by_task.items() if len(lids) > 1}
    if dup_active:
        raise RuntimeError(
            f"Cannot enforce {ACTIVE_INDEX}: multiple ACTIVE leases found for tasks: {dup_active}"
        )

    dup_tokens = {f"{tid}:{tok}": lids for (tid, tok), lids in by_task_token.items() if len(lids) > 1}
    if dup_tokens:
        raise RuntimeError(
            f"Cannot enforce {TOKEN_INDEX}: duplicate (task_id, fencing_token) pairs found: {dup_tokens}"
        )

    # Reconcile durable queue counter upward only; never reduce an existing counter.
    for task_id, max_tok in max_token_by_task.items():
        conn.execute(
            sa.update(task_queue)
            .where(
                task_queue.c.task_id == task_id,
                task_queue.c.current_fencing_token < max_tok,
            )
            .values(current_fencing_token=max_tok)
        )

    op.create_index(
        ACTIVE_INDEX,
        "task_leases",
        ["task_id"],
        unique=True,
        sqlite_where=sa.text("status = 'ACTIVE'"),
        postgresql_where=sa.text("status = 'ACTIVE'"),
    )
    op.create_index(
        TOKEN_INDEX,
        "task_leases",
        ["task_id", "fencing_token"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(TOKEN_INDEX, table_name="task_leases")
    op.drop_index(ACTIVE_INDEX, table_name="task_leases")
