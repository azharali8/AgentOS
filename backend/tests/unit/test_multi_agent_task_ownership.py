"""
Regression tests for multi-agent task ownership lifecycle and approval RBAC:
- POST /api/multi-agent/run attaches project ownership before graph execution
- GET /api/multi-agent/{task_id}* enforces owner/project isolation
- POST /api/multi-agent/{task_id}/resolve requires DEVELOPER role AND task ownership
- Idempotent requests do not duplicate or reassign ownership
- Attachment failures prevent graph creation/execution
"""

import threading
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app.auth.service import AuthenticatedUser, UserRole, get_current_user
from backend.app.config.settings import settings
from backend.app.main import app
from backend.app.models.task import TaskRequest
from backend.app.services import multi_agent_service as multi_agent_service_mod
from backend.app.services.multi_agent_service import MultiAgentService
from backend.app.services.project_service import ProjectService
from backend.app.services.task_service import TaskService


@pytest.fixture(autouse=True)
def _enable_auth_and_restore_overrides(monkeypatch):
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    previous = dict(app.dependency_overrides)
    yield
    app.dependency_overrides.clear()
    app.dependency_overrides.update(previous)


@pytest.fixture()
def two_users_with_projects(tmp_path, monkeypatch):
    user_a = f"u-ma-a-{uuid4().hex[:6]}"
    user_b = f"u-ma-b-{uuid4().hex[:6]}"

    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws_a))
    proj_a = ProjectService.register(ws_a, "MA Project A", user_a)

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws_b))
    proj_b = ProjectService.register(ws_b, "MA Project B", user_b)

    unscoped = TaskService.create_task(TaskRequest(instruction="Unscoped legacy multi-agent task"))

    return {
        "user_a": user_a,
        "user_b": user_b,
        "proj_a": proj_a,
        "proj_b": proj_b,
        "unscoped_task_id": unscoped.task_id,
    }


def _as_user(user_id: str, role: UserRole) -> TestClient:
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        user_id=user_id, username=user_id, role=role
    )
    return TestClient(app)


class _SyncDummyThread:
    def __init__(self, target=None, daemon=None, name=None):
        self._target = target

    def start(self):
        if self._target:
            self._target()


class _FakeSnap:
    next = ()
    values = {}


def test_multi_agent_run_attaches_ownership_before_graph_execution(two_users_with_projects, monkeypatch):
    ctx = two_users_with_projects
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_a"]["workspace_path"])

    scope_at_invoke = []

    class _FakeGraph:
        def invoke(self, state, config=None):
            scope_at_invoke.append(ProjectService.task_scope(state["task_id"], ctx["user_a"]))
            return {
                "task_id": state["task_id"],
                "user_instruction": state["user_instruction"],
                "status": "COMPLETED",
                "subtasks": [],
                "completed_subtask_ids": [],
                "aggregated_results": {},
                "final_response": "done",
            }

        def get_state(self, config):
            return _FakeSnap()

    monkeypatch.setattr(multi_agent_service_mod, "get_multi_agent_graph", lambda: _FakeGraph())
    monkeypatch.setattr(threading, "Thread", _SyncDummyThread)
    monkeypatch.setattr(
        multi_agent_service_mod.MultiAgentService,
        "resume_approval",
        lambda task_id, approved=True: TaskService.get_task(task_id),
    )

    client_a = _as_user(ctx["user_a"], UserRole.DEVELOPER)
    resp = client_a.post("/api/multi-agent/run", json={"instruction": "Analyze codebase", "sync": False})
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]

    # Ownership persisted BEFORE graph.invoke executed
    assert len(scope_at_invoke) == 1
    assert scope_at_invoke[0]["project_id"] == ctx["proj_a"]["project_id"]

    # Owner can access status, subtasks, messages, report using the exact returned task_id
    assert client_a.get(f"/api/multi-agent/{task_id}").status_code == 200
    assert client_a.get(f"/api/multi-agent/{task_id}/subtasks").status_code == 200
    assert client_a.get(f"/api/multi-agent/{task_id}/messages").status_code == 200
    assert client_a.get(f"/api/multi-agent/{task_id}/report").status_code == 200

    # User B (even DEVELOPER) gets 404 on User A's newly created task
    client_b = _as_user(ctx["user_b"], UserRole.DEVELOPER)
    assert client_b.get(f"/api/multi-agent/{task_id}").status_code == 404
    assert client_b.get(f"/api/multi-agent/{task_id}/subtasks").status_code == 404
    assert client_b.get(f"/api/multi-agent/{task_id}/messages").status_code == 404
    assert client_b.get(f"/api/multi-agent/{task_id}/report").status_code == 404
    assert client_b.post(f"/api/multi-agent/{task_id}/resolve", json={"approved": True}).status_code == 404

    # Unscoped legacy task remains inaccessible to non-ADMIN
    assert client_a.get(f"/api/multi-agent/{ctx['unscoped_task_id']}").status_code == 404


def test_multi_agent_run_rejects_without_active_project(monkeypatch):
    started = []
    monkeypatch.setattr(MultiAgentService, "start_task", lambda **kw: started.append(kw))
    client = _as_user(f"u-noproj-{uuid4().hex[:6]}", UserRole.USER)
    resp = client.post("/api/multi-agent/run", json={"instruction": "Analyze codebase"})
    assert resp.status_code == 409
    assert started == []


def test_multi_agent_run_rejects_foreign_project_id_before_task_creation(two_users_with_projects, monkeypatch):
    ctx = two_users_with_projects
    started = []
    monkeypatch.setattr(MultiAgentService, "start_task", lambda **kw: started.append(kw))
    client_a = _as_user(ctx["user_a"], UserRole.USER)
    resp = client_a.post(
        "/api/multi-agent/run",
        json={"instruction": "Analyze codebase", "project_id": ctx["proj_b"]["project_id"]},
    )
    assert resp.status_code == 404
    assert started == []


def test_multi_agent_start_task_rejects_partial_ownership_args():
    with pytest.raises(ValueError, match="Both project_id and owner_id"):
        MultiAgentService.start_task("Partial args", project_id="proj-only")
    with pytest.raises(ValueError, match="Both project_id and owner_id"):
        MultiAgentService.start_task("Partial args", owner_id="owner-only")


def test_multi_agent_start_task_does_not_start_graph_if_attach_fails(two_users_with_projects, monkeypatch):
    ctx = two_users_with_projects
    graph_called = []

    def _boom(*args, **kwargs):
        raise RuntimeError("attach boom")

    monkeypatch.setattr(ProjectService, "attach_task", _boom)
    monkeypatch.setattr(multi_agent_service_mod, "get_multi_agent_graph", lambda: graph_called.append(True))

    with pytest.raises(RuntimeError, match="attach boom"):
        MultiAgentService.start_task(
            "Should fail before graph",
            sync=False,
            project_id=ctx["proj_a"]["project_id"],
            owner_id=ctx["user_a"],
        )

    assert graph_called == []


def test_multi_agent_start_task_idempotent_same_and_conflicting_owner(two_users_with_projects, monkeypatch):
    ctx = two_users_with_projects
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_a"]["workspace_path"])

    class _FakeGraph:
        def invoke(self, state, config=None):
            return {
                "task_id": state["task_id"],
                "user_instruction": state["user_instruction"],
                "status": "COMPLETED",
                "final_response": "ok",
            }

        def get_state(self, config):
            return _FakeSnap()

    monkeypatch.setattr(multi_agent_service_mod, "get_multi_agent_graph", lambda: _FakeGraph())

    idem_key = f"idem-{uuid4().hex[:8]}"
    first = MultiAgentService.start_task(
        "Idempotent work",
        idempotency_key=idem_key,
        sync=True,
        project_id=ctx["proj_a"]["project_id"],
        owner_id=ctx["user_a"],
    )
    # Repeat with same owner/project must NOT duplicate attachment or crash
    second = MultiAgentService.start_task(
        "Idempotent work",
        idempotency_key=idem_key,
        sync=True,
        project_id=ctx["proj_a"]["project_id"],
        owner_id=ctx["user_a"],
    )
    assert second.task_id == first.task_id

    # Repeat with a different owner/project must fail closed
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_b"]["workspace_path"])
    with pytest.raises(Exception):
        MultiAgentService.start_task(
            "Idempotent work",
            idempotency_key=idem_key,
            sync=True,
            project_id=ctx["proj_b"]["project_id"],
            owner_id=ctx["user_b"],
        )


@pytest.mark.parametrize("role", [UserRole.VIEWER, UserRole.USER])
def test_insufficient_roles_cannot_resolve_multi_agent_approval(role, two_users_with_projects, monkeypatch):
    ctx = two_users_with_projects
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_a"]["workspace_path"])
    task = TaskService.create_task(TaskRequest(instruction="Needs approval"))
    ProjectService.attach_task(task.task_id, ctx["proj_a"]["project_id"], None, ctx["user_a"], "Needs approval")

    monkeypatch.setattr(
        MultiAgentService,
        "resume_approval",
        lambda **kw: pytest.fail("resume_approval must not be called for insufficient role"),
    )

    client = _as_user(ctx["user_a"], role)
    resp = client.post(f"/api/multi-agent/{task.task_id}/resolve", json={"approved": True})
    assert resp.status_code == 403


def test_developer_owner_can_resolve_own_multi_agent_approval(two_users_with_projects, monkeypatch):
    ctx = two_users_with_projects
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_a"]["workspace_path"])
    task = TaskService.create_task(TaskRequest(instruction="Needs dev approval"))
    ProjectService.attach_task(task.task_id, ctx["proj_a"]["project_id"], None, ctx["user_a"], "Needs dev approval")

    resumed = []
    monkeypatch.setattr(
        MultiAgentService,
        "resume_approval",
        lambda task_id, approved=True, **kwargs: resumed.append((task_id, approved)) or task,
    )

    client_a = _as_user(ctx["user_a"], UserRole.DEVELOPER)
    resp = client_a.post(f"/api/multi-agent/{task.task_id}/resolve", json={"approved": True})
    assert resp.status_code == 200
    assert resumed == [(task.task_id, True)]


def test_existing_unscoped_task_cannot_be_claimed_by_task_id(two_users_with_projects, monkeypatch):
    ctx = two_users_with_projects
    attach_called = []
    graph_called = []

    monkeypatch.setattr(ProjectService, "attach_task", lambda *a, **kw: attach_called.append((a, kw)))
    monkeypatch.setattr(multi_agent_service_mod, "get_multi_agent_graph", lambda: graph_called.append(True))

    with pytest.raises(ValueError, match="existing unscoped task"):
        MultiAgentService.start_task(
            "Unscoped legacy multi-agent task",
            task_id=ctx["unscoped_task_id"],
            sync=False,
            project_id=ctx["proj_a"]["project_id"],
            owner_id=ctx["user_a"],
        )

    assert attach_called == []
    assert graph_called == []


def test_existing_unscoped_task_cannot_be_claimed_by_idempotency_key(two_users_with_projects, monkeypatch):
    ctx = two_users_with_projects
    idem_key = f"unscoped-idem-{uuid4().hex[:8]}"
    TaskService.create_task(TaskRequest(instruction="Shared unscoped instruction"), idempotency_key=idem_key)

    attach_called = []
    graph_called = []

    monkeypatch.setattr(ProjectService, "attach_task", lambda *a, **kw: attach_called.append((a, kw)))
    monkeypatch.setattr(multi_agent_service_mod, "get_multi_agent_graph", lambda: graph_called.append(True))

    with pytest.raises(ValueError, match="existing unscoped task"):
        MultiAgentService.start_task(
            "Shared unscoped instruction",
            idempotency_key=idem_key,
            sync=False,
            project_id=ctx["proj_a"]["project_id"],
            owner_id=ctx["user_a"],
        )

    assert attach_called == []
    assert graph_called == []


def test_unscoped_service_caller_without_ownership_args_remains_compatible(monkeypatch):
    class _FakeGraph:
        def invoke(self, state, config=None):
            return {
                "task_id": state["task_id"],
                "user_instruction": state["user_instruction"],
                "status": "COMPLETED",
                "final_response": "ok",
            }

        def get_state(self, config):
            return _FakeSnap()

    monkeypatch.setattr(multi_agent_service_mod, "get_multi_agent_graph", lambda: _FakeGraph())
    task = MultiAgentService.start_task("Direct unscoped service call", sync=True)
    assert task is not None
    assert task.status.value == "COMPLETED"


def test_interleaved_unscoped_idempotency_insert_cannot_be_claimed(two_users_with_projects, monkeypatch):
    """Simulate another invocation inserting an unscoped task after any pre-check."""
    ctx = two_users_with_projects
    idem_key = f"race-idem-{uuid4().hex[:8]}"
    instruction = "Interleaved unscoped task"

    # Pre-existing unscoped task that must NOT be claimed or errored.
    existing = TaskService.create_task(TaskRequest(instruction=instruction), idempotency_key=idem_key)

    attach_called = []
    set_error_called = []
    graph_called = []

    monkeypatch.setattr(ProjectService, "attach_task", lambda *a, **kw: attach_called.append((a, kw)))
    monkeypatch.setattr(TaskService, "set_error", lambda tid, err: set_error_called.append((tid, err)))
    monkeypatch.setattr(multi_agent_service_mod, "get_multi_agent_graph", lambda: graph_called.append(True))

    # Simulate the new single-session contract returning (existing, created=False)
    monkeypatch.setattr(
        TaskService,
        "create_task_with_status",
        lambda req, idempotency_key=None: (existing, False),
    )
    # Also simulate create_task returning existing (for pre-fix red check)
    monkeypatch.setattr(
        TaskService,
        "create_task",
        lambda req, idempotency_key=None: existing,
    )
    # Make any separate pre-check query see no rows (reproducing the TOCTOU window)
    from backend.app.db import database as db_mod
    real_get_db_session = db_mod.get_db_session

    from contextlib import contextmanager

    @contextmanager
    def _empty_precheck_session():
        with real_get_db_session() as db:
            class _EmptyQuery:
                def filter(self, *a, **kw):
                    return self

                def all(self):
                    return []

            orig_query = db.query
            db.query = lambda model: _EmptyQuery() if model.__name__ == "TaskModel" else orig_query(model)
            yield db

    monkeypatch.setattr(db_mod, "get_db_session", _empty_precheck_session)

    with pytest.raises(ValueError, match="existing unscoped task"):
        MultiAgentService.start_task(
            instruction,
            idempotency_key=idem_key,
            sync=False,
            project_id=ctx["proj_a"]["project_id"],
            owner_id=ctx["user_a"],
        )

    assert attach_called == []
    assert set_error_called == []
    assert graph_called == []


def test_foreign_owner_and_conflicting_project_collisions_do_not_error_or_attach(
    two_users_with_projects, tmp_path, monkeypatch
):
    ctx = two_users_with_projects
    ws_a2 = tmp_path / "ws_a2"
    ws_a2.mkdir()
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws_a2))
    proj_a2 = ProjectService.register(ws_a2, "MA Project A2", ctx["user_a"])

    idem_key = f"collide-idem-{uuid4().hex[:8]}"
    instruction = "Owned task for collision test"
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_a"]["workspace_path"])
    existing = TaskService.create_task(TaskRequest(instruction=instruction), idempotency_key=idem_key)
    ProjectService.attach_task(existing.task_id, ctx["proj_a"]["project_id"], None, ctx["user_a"], instruction)

    attach_called = []
    set_error_called = []
    graph_called = []
    monkeypatch.setattr(ProjectService, "attach_task", lambda *a, **kw: attach_called.append((a, kw)))
    monkeypatch.setattr(TaskService, "set_error", lambda tid, err: set_error_called.append((tid, err)))
    monkeypatch.setattr(multi_agent_service_mod, "get_multi_agent_graph", lambda: graph_called.append(True))

    # Foreign owner collision
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_b"]["workspace_path"])
    with pytest.raises(Exception):
        MultiAgentService.start_task(
            instruction,
            idempotency_key=idem_key,
            sync=False,
            project_id=ctx["proj_b"]["project_id"],
            owner_id=ctx["user_b"],
        )

    # Same owner, conflicting project collision
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_a"]["workspace_path"])
    with pytest.raises(ValueError, match="different project"):
        MultiAgentService.start_task(
            instruction,
            idempotency_key=idem_key,
            sync=False,
            project_id=proj_a2["project_id"],
            owner_id=ctx["user_a"],
        )

    assert attach_called == []
    assert set_error_called == []
    assert graph_called == []


def test_explicit_task_id_same_scope_does_not_duplicate_attach(two_users_with_projects, monkeypatch):
    ctx = two_users_with_projects
    instruction = "Explicit same-scope task"
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", ctx["proj_a"]["workspace_path"])
    existing = TaskService.create_task(TaskRequest(instruction=instruction))
    ProjectService.attach_task(existing.task_id, ctx["proj_a"]["project_id"], None, ctx["user_a"], instruction)

    attach_called = []
    monkeypatch.setattr(ProjectService, "attach_task", lambda *a, **kw: attach_called.append((a, kw)))

    class _FakeGraph:
        def invoke(self, state, config=None):
            return {
                "task_id": state["task_id"],
                "user_instruction": state["user_instruction"],
                "status": "COMPLETED",
                "final_response": "ok",
            }

        def get_state(self, config):
            return _FakeSnap()

    monkeypatch.setattr(multi_agent_service_mod, "get_multi_agent_graph", lambda: _FakeGraph())

    result = MultiAgentService.start_task(
        instruction,
        task_id=existing.task_id,
        sync=True,
        project_id=ctx["proj_a"]["project_id"],
        owner_id=ctx["user_a"],
    )
    assert result.task_id == existing.task_id
    assert result.status.value == "COMPLETED"
    assert attach_called == []


def test_attach_failure_marks_only_newly_created_task_errored(two_users_with_projects, monkeypatch):
    ctx = two_users_with_projects
    set_error_called = []
    graph_called = []
    real_set_error = TaskService.set_error

    monkeypatch.setattr(
        ProjectService,
        "attach_task",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("attach failure")),
    )
    monkeypatch.setattr(
        TaskService,
        "set_error",
        lambda tid, err: set_error_called.append((tid, err)) or real_set_error(tid, err),
    )
    monkeypatch.setattr(multi_agent_service_mod, "get_multi_agent_graph", lambda: graph_called.append(True))

    with pytest.raises(RuntimeError, match="attach failure"):
        MultiAgentService.start_task(
            "Fresh task attach fails",
            sync=False,
            project_id=ctx["proj_a"]["project_id"],
            owner_id=ctx["user_a"],
        )

    assert len(set_error_called) == 1
    assert set_error_called[0][0] != ctx["unscoped_task_id"]
    assert graph_called == []
