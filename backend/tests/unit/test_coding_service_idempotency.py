"""
Phase 2A regression tests for CodingService.start_coding_task() idempotency
collision protection and ownership safety.

Invariant: CodingService must never modify the status or metadata of a
pre-existing task due to an idempotency collision or ownership conflict.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from backend.app.config.settings import settings
from backend.app.models.task import TaskRequest, TaskStatus
from backend.app.services import coding_service as coding_service_mod
from backend.app.services.coding_service import CodingService
from backend.app.services.project_service import ProjectService
from backend.app.services.task_service import TaskService


@pytest.fixture()
def coding_idem_ctx(tmp_path, monkeypatch):
    user_a = f"u-cs-a-{uuid4().hex[:6]}"
    user_b = f"u-cs-b-{uuid4().hex[:6]}"

    ws_a1 = tmp_path / "ws_a1"
    ws_a2 = tmp_path / "ws_a2"
    ws_b = tmp_path / "ws_b"
    ws_a1.mkdir()
    ws_a2.mkdir()
    ws_b.mkdir()

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws_a1))
    proj_a1 = ProjectService.register(ws_a1, "Coding Proj A1", user_a)

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws_a2))
    proj_a2 = ProjectService.register(ws_a2, "Coding Proj A2", user_a)

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws_b))
    proj_b = ProjectService.register(ws_b, "Coding Proj B", user_b)

    return {
        "user_a": user_a,
        "user_b": user_b,
        "proj_a1": proj_a1,
        "proj_a2": proj_a2,
        "proj_b": proj_b,
    }


class _FakeSnap:
    next = ()
    values = {}


def _make_fake_graph(on_invoke=None):
    class _FakeGraph:
        def invoke(self, state, config=None):
            if on_invoke:
                on_invoke(state, config)
            return {
                "task_id": state["task_id"],
                "final_status": "COMPLETED",
                "final_response": "ok",
            }

        def get_state(self, config):
            return _FakeSnap()

    return _FakeGraph()


# ── Test 1: Existing task belongs to another user ───────────────────────────

def test_idempotency_collision_other_user_preserves_existing_task(coding_idem_ctx, monkeypatch):
    ctx = coding_idem_ctx
    idem_key = f"cs-idem-user-{uuid4().hex[:8]}"
    instruction = "Refactor billing module"

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_a1"]["workspace_path"])
    existing = TaskService.create_task(TaskRequest(instruction=instruction), idempotency_key=idem_key)
    ProjectService.attach_task(existing.task_id, ctx["proj_a1"]["project_id"], None, ctx["user_a"], instruction)

    set_error_calls = []
    graph_calls = []
    real_set_error = TaskService.set_error
    monkeypatch.setattr(TaskService, "set_error", lambda tid, err: set_error_calls.append((tid, err)) or real_set_error(tid, err))
    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: graph_calls.append(True) or _make_fake_graph())

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_b"]["workspace_path"])
    with pytest.raises(ValueError, match="different project|owner"):
        CodingService.start_coding_task(
            instruction=instruction,
            idempotency_key=idem_key,
            sync=True,
            project_id=ctx["proj_b"]["project_id"],
            owner_id=ctx["user_b"],
        )

    assert set_error_calls == []
    assert graph_calls == []
    after = TaskService.get_task(existing.task_id)
    assert after.status == TaskStatus.PENDING
    assert after.error is None
    assert ProjectService.task_scope(existing.task_id, ctx["user_a"])["project_id"] == ctx["proj_a1"]["project_id"]


# ── Test 2: Existing task belongs to another project (same owner) ───────────

def test_idempotency_collision_other_project_preserves_existing_task(coding_idem_ctx, monkeypatch):
    ctx = coding_idem_ctx
    idem_key = f"cs-idem-proj-{uuid4().hex[:8]}"
    instruction = "Fix parser bug"

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_a1"]["workspace_path"])
    existing = TaskService.create_task(TaskRequest(instruction=instruction), idempotency_key=idem_key)
    ProjectService.attach_task(existing.task_id, ctx["proj_a1"]["project_id"], None, ctx["user_a"], instruction)

    set_error_calls = []
    attach_calls = []
    graph_calls = []
    monkeypatch.setattr(TaskService, "set_error", lambda tid, err: set_error_calls.append((tid, err)))
    monkeypatch.setattr(ProjectService, "attach_task", lambda *a, **kw: attach_calls.append((a, kw)))
    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: graph_calls.append(True) or _make_fake_graph())

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_a2"]["workspace_path"])
    with pytest.raises(ValueError, match="different project"):
        CodingService.start_coding_task(
            instruction=instruction,
            idempotency_key=idem_key,
            sync=True,
            project_id=ctx["proj_a2"]["project_id"],
            owner_id=ctx["user_a"],
        )

    assert set_error_calls == []
    assert attach_calls == []
    assert graph_calls == []
    after = TaskService.get_task(existing.task_id)
    assert after.status == TaskStatus.PENDING
    assert after.error is None


# ── Test 3: Existing task is unscoped ───────────────────────────────────────

def test_idempotency_collision_unscoped_task_cannot_be_claimed(coding_idem_ctx, monkeypatch):
    ctx = coding_idem_ctx
    idem_key = f"cs-idem-unscoped-{uuid4().hex[:8]}"
    instruction = "Unscoped coding task"

    existing = TaskService.create_task(TaskRequest(instruction=instruction), idempotency_key=idem_key)

    set_error_calls = []
    attach_calls = []
    graph_calls = []
    monkeypatch.setattr(TaskService, "set_error", lambda tid, err: set_error_calls.append((tid, err)))
    monkeypatch.setattr(ProjectService, "attach_task", lambda *a, **kw: attach_calls.append((a, kw)))
    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: graph_calls.append(True) or _make_fake_graph())

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_a1"]["workspace_path"])
    with pytest.raises(ValueError, match="existing unscoped task"):
        CodingService.start_coding_task(
            instruction=instruction,
            idempotency_key=idem_key,
            sync=True,
            project_id=ctx["proj_a1"]["project_id"],
            owner_id=ctx["user_a"],
        )

    assert set_error_calls == []
    assert attach_calls == []
    assert graph_calls == []
    assert ProjectService.task_scope(existing.task_id) == {}
    assert TaskService.get_task(existing.task_id).status == TaskStatus.PENDING


# ── Test 4: Same owner and same project idempotent retry ────────────────────

def test_same_owner_same_project_retry_does_not_duplicate_attach(coding_idem_ctx, monkeypatch):
    ctx = coding_idem_ctx
    idem_key = f"cs-idem-same-{uuid4().hex[:8]}"
    instruction = "Idempotent coding task"

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_a1"]["workspace_path"])
    existing = TaskService.create_task(TaskRequest(instruction=instruction), idempotency_key=idem_key)
    ProjectService.attach_task(existing.task_id, ctx["proj_a1"]["project_id"], None, ctx["user_a"], instruction)

    attach_calls = []
    real_attach = ProjectService.attach_task
    monkeypatch.setattr(ProjectService, "attach_task", lambda *a, **kw: attach_calls.append((a, kw)) or real_attach(*a, **kw))
    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _make_fake_graph())

    result = CodingService.start_coding_task(
        instruction=instruction,
        idempotency_key=idem_key,
        sync=True,
        project_id=ctx["proj_a1"]["project_id"],
        owner_id=ctx["user_a"],
    )

    assert result.task_id == existing.task_id
    assert attach_calls == []
    assert result.status == TaskStatus.COMPLETED


# ── Test 5: Fresh idempotency key attaches ownership before graph ───────────

def test_fresh_idempotency_key_attaches_before_graph_invoke(coding_idem_ctx, monkeypatch):
    ctx = coding_idem_ctx
    idem_key = f"cs-idem-fresh-{uuid4().hex[:8]}"
    instruction = "Fresh coding task"
    scope_at_invoke = []

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_a1"]["workspace_path"])
    monkeypatch.setattr(
        coding_service_mod,
        "get_coding_graph",
        lambda: _make_fake_graph(
            on_invoke=lambda state, cfg: scope_at_invoke.append(
                ProjectService.task_scope(state["task_id"], ctx["user_a"])
            )
        ),
    )

    result = CodingService.start_coding_task(
        instruction=instruction,
        idempotency_key=idem_key,
        sync=True,
        project_id=ctx["proj_a1"]["project_id"],
        owner_id=ctx["user_a"],
    )

    assert len(scope_at_invoke) == 1
    assert scope_at_invoke[0]["project_id"] == ctx["proj_a1"]["project_id"]
    assert result.status == TaskStatus.COMPLETED


# ── Test 6: Attachment failure on newly created task marks only new task ────

def test_attach_failure_marks_only_newly_created_task_failed(coding_idem_ctx, monkeypatch):
    ctx = coding_idem_ctx
    idem_key = f"cs-idem-fail-{uuid4().hex[:8]}"
    instruction = "Attach fails coding task"
    other = TaskService.create_task(TaskRequest(instruction="Unrelated task"))

    graph_calls = []

    def _boom(*args, **kwargs):
        raise RuntimeError("attach boom")

    monkeypatch.setattr(ProjectService, "attach_task", _boom)
    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: graph_calls.append(True) or _make_fake_graph())

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_a1"]["workspace_path"])
    with pytest.raises(RuntimeError, match="attach boom"):
        CodingService.start_coding_task(
            instruction=instruction,
            idempotency_key=idem_key,
            sync=True,
            project_id=ctx["proj_a1"]["project_id"],
            owner_id=ctx["user_a"],
        )

    assert graph_calls == []
    assert TaskService.get_task(other.task_id).status == TaskStatus.PENDING


# ── Test 7: Unscoped internal caller remains compatible ─────────────────────

def test_unscoped_coding_service_caller_remains_compatible(monkeypatch):
    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _make_fake_graph())
    result = CodingService.start_coding_task(instruction="Internal unscoped coding task", sync=True)
    assert result is not None
    assert result.status == TaskStatus.COMPLETED


# ── Test 8: Both-or-neither validation ──────────────────────────────────────

def test_partial_ownership_args_rejected():
    with pytest.raises(ValueError, match="Both project_id and owner_id"):
        CodingService.start_coding_task("Partial coding", project_id="proj-only")
    with pytest.raises(ValueError, match="Both project_id and owner_id"):
        CodingService.start_coding_task("Partial coding", owner_id="owner-only")
