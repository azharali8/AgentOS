"""
Regression tests for legacy API authentication, RBAC, and cross-user isolation:
- /api/approvals*
- /api/coding*
- /api/dashboard/approvals & /api/dashboard/overview
"""

from uuid import uuid4
import pytest
from fastapi.testclient import TestClient

from backend.app.auth.service import AuthenticatedUser, UserRole, get_current_user
from backend.app.config.settings import settings
from backend.app.main import app
from backend.app.models.approval import ApprovalRequest, ApprovalStatus
from backend.app.models.task import TaskRequest, TaskResult, TaskStatus
from backend.app.models.tool import RiskLevel
from backend.app.security.approval import ApprovalManager
from backend.app.services.agent_service import AgentService
from backend.app.services.coding_service import CodingService
from backend.app.services.project_service import ProjectService
from backend.app.services.task_service import TaskService


@pytest.fixture(autouse=True)
def _enable_auth_and_clean_overrides(monkeypatch):
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    previous = dict(app.dependency_overrides)
    yield
    app.dependency_overrides.clear()
    app.dependency_overrides.update(previous)


@pytest.fixture()
def isolated_users_with_approvals(tmp_path, monkeypatch):
    user_a = f"u-leg-a-{uuid4().hex[:6]}"
    user_b = f"u-leg-b-{uuid4().hex[:6]}"

    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws_a))
    proj_a = ProjectService.register(ws_a, "Legacy Proj A", user_a)
    task_a = TaskService.create_task(TaskRequest(instruction="User A task"))
    ProjectService.attach_task(task_a.task_id, proj_a["project_id"], None, user_a, "Task A")

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws_b))
    proj_b = ProjectService.register(ws_b, "Legacy Proj B", user_b)
    task_b = TaskService.create_task(TaskRequest(instruction="User B task"))
    ProjectService.attach_task(task_b.task_id, proj_b["project_id"], None, user_b, "Task B")

    unscoped_task = TaskService.create_task(TaskRequest(instruction="Unscoped legacy task"))

    app_a_id = f"app-a-{uuid4().hex[:8]}"
    app_b_id = f"app-b-{uuid4().hex[:8]}"
    app_unscoped_id = f"app-u-{uuid4().hex[:8]}"

    for app_id, t_id in ((app_a_id, task_a.task_id), (app_b_id, task_b.task_id), (app_unscoped_id, unscoped_task.task_id)):
        ApprovalManager.request_approval(
            ApprovalRequest(
                approval_id=app_id,
                task_id=t_id,
                step_id="step-1",
                tool_name="code_patch",
                operation="apply",
                arguments_hash="h",
                arguments_summary={"file": "app.py"},
                risk_level=RiskLevel.HIGH,
                reason="Approval needed",
            )
        )

    return {
        "user_a": user_a,
        "user_b": user_b,
        "task_a_id": task_a.task_id,
        "task_b_id": task_b.task_id,
        "unscoped_task_id": unscoped_task.task_id,
        "app_a_id": app_a_id,
        "app_b_id": app_b_id,
        "app_unscoped_id": app_unscoped_id,
    }


def _as_user(user_id: str, role: UserRole) -> TestClient:
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        user_id=user_id, username=user_id, role=role
    )
    return TestClient(app)


# ─── 1. Unauthenticated Requests (401) ──────────────────────────────────────


def test_unauthenticated_legacy_approvals_rejected():
    client = TestClient(app)
    assert client.get("/api/approvals").status_code == 401
    assert client.get("/api/approvals/any-id").status_code == 401
    assert client.post("/api/approvals/any-id/resolve", json={"status": "APPROVED"}).status_code == 401


def test_unauthenticated_legacy_coding_rejected():
    client = TestClient(app)
    assert client.post("/api/coding/run", json={"instruction": "Build a health check"}).status_code == 401
    assert client.get("/api/coding/any-task-id").status_code == 401
    assert client.get("/api/coding/any-task-id/diagnosis").status_code == 401
    assert client.get("/api/coding/any-task-id/report").status_code == 401
    assert client.post("/api/coding/any-task-id/resolve", json={"approved": True}).status_code == 401


# ─── 2. Role Authorization (403) ──────────────────────────────────────────────


@pytest.mark.parametrize("role", [UserRole.VIEWER, UserRole.USER])
def test_insufficient_roles_cannot_resolve_legacy_approvals(role, isolated_users_with_approvals, monkeypatch):
    data = isolated_users_with_approvals
    monkeypatch.setattr(AgentService, "resolve_approval", lambda **kw: pytest.fail("Should not resolve approval"))
    monkeypatch.setattr(CodingService, "resume_approval", lambda **kw: pytest.fail("Should not resume coding"))
    client = _as_user(data["user_a"], role)
    assert client.post(f"/api/approvals/{data['app_a_id']}/resolve", json={"status": "APPROVED"}).status_code == 403
    assert client.post(f"/api/coding/{data['task_a_id']}/resolve", json={"approved": True}).status_code == 403


def test_viewer_cannot_run_legacy_coding(isolated_users_with_approvals, monkeypatch):
    data = isolated_users_with_approvals
    monkeypatch.setattr(CodingService, "start_coding_task", lambda **kw: pytest.fail("Should not start coding"))
    client = _as_user(data["user_a"], UserRole.VIEWER)
    assert client.post("/api/coding/run", json={"instruction": "Create hello world"}).status_code == 403


# ─── 3. Cross-User, Unscoped & Nonexistent Isolation ──────────────────────────


def test_user_a_cannot_access_or_resolve_user_b_approvals(isolated_users_with_approvals, monkeypatch):
    data = isolated_users_with_approvals
    called = []
    monkeypatch.setattr(AgentService, "resolve_approval", lambda **kw: called.append(kw))

    client = _as_user(data["user_a"], UserRole.DEVELOPER)

    # List filters out User B's and unscoped approvals
    listed_ids = {item["approval_id"] for item in client.get("/api/approvals").json()}
    assert data["app_a_id"] in listed_ids
    assert data["app_b_id"] not in listed_ids
    assert data["app_unscoped_id"] not in listed_ids

    # Direct read blocked for User B, unscoped, and nonexistent
    assert client.get(f"/api/approvals/{data['app_b_id']}").status_code == 404
    assert client.get(f"/api/approvals/{data['app_unscoped_id']}").status_code == 404
    assert client.get("/api/approvals/does-not-exist").status_code == 404

    # Direct resolve blocked for User B and unscoped, without invoking AgentService
    assert client.post(f"/api/approvals/{data['app_b_id']}/resolve", json={"status": "APPROVED"}).status_code == 404
    assert client.post(f"/api/approvals/{data['app_unscoped_id']}/resolve", json={"status": "APPROVED"}).status_code == 404
    assert called == []


def test_user_a_cannot_access_or_resolve_user_b_coding(isolated_users_with_approvals, monkeypatch):
    data = isolated_users_with_approvals
    resumed = []
    monkeypatch.setattr(CodingService, "get_coding_state", lambda tid: {"status": "WAITING_APPROVAL", "iteration": 1})
    monkeypatch.setattr(CodingService, "get_diagnosis", lambda tid: {"summary": "secret diagnosis"})
    monkeypatch.setattr(CodingService, "get_final_report", lambda tid: {"task_id": tid, "final_response": "secret"})
    monkeypatch.setattr(CodingService, "resume_approval", lambda **kw: resumed.append(kw))

    client = _as_user(data["user_a"], UserRole.DEVELOPER)

    for forbidden_id in (data["task_b_id"], data["unscoped_task_id"], "missing-task-id"):
        assert client.get(f"/api/coding/{forbidden_id}").status_code == 404
        assert client.get(f"/api/coding/{forbidden_id}/diagnosis").status_code == 404
        assert client.get(f"/api/coding/{forbidden_id}/report").status_code == 404
        assert client.post(f"/api/coding/{forbidden_id}/resolve", json={"approved": True}).status_code == 404

    assert resumed == []


def test_dashboard_approvals_and_overview_filter_by_owner(isolated_users_with_approvals):
    data = isolated_users_with_approvals
    client = _as_user(data["user_a"], UserRole.USER)

    dash_ids = {item["approval_id"] for item in client.get("/api/dashboard/approvals").json()}
    assert data["app_a_id"] in dash_ids
    assert data["app_b_id"] not in dash_ids
    assert data["app_unscoped_id"] not in dash_ids

    overview = client.get("/api/dashboard/overview").json()
    pending_ids = {item["approval_id"] for item in overview["approvals_pending"]}
    assert data["app_a_id"] in pending_ids
    assert data["app_b_id"] not in pending_ids
    assert data["app_unscoped_id"] not in pending_ids


# ─── 4. Authorized Owner Behavior ─────────────────────────────────────────────


def test_authorized_owner_can_access_and_resolve_own_resources(isolated_users_with_approvals, monkeypatch):
    data = isolated_users_with_approvals
    task_a_obj = TaskService.get_task(data["task_a_id"])

    monkeypatch.setattr(AgentService, "resolve_approval", lambda **kw: task_a_obj)
    monkeypatch.setattr(CodingService, "get_coding_state", lambda tid: {"status": "WAITING_APPROVAL", "iteration": 1})
    monkeypatch.setattr(CodingService, "get_diagnosis", lambda tid: {"summary": "own diagnosis"})
    monkeypatch.setattr(CodingService, "get_final_report", lambda tid: {"task_id": tid, "final_response": "ok"})
    monkeypatch.setattr(CodingService, "resume_approval", lambda **kw: task_a_obj)

    import threading
    from backend.app.services import coding_service as coding_service_mod

    scope_at_graph_start = []

    class _FakeGraph:
        def invoke(self, state, config=None):
            tid = state["task_id"]
            scope_at_graph_start.append(ProjectService.task_scope(tid, data["user_a"]))
            return {"status": "COMPLETED", "final_status": "COMPLETED", "final_response": "ok"}

        def get_state(self, config):
            return type("Snap", (), {"next": (), "values": {}})()

    class _SyncDummyThread:
        def __init__(self, target=None, daemon=None, name=None):
            self._target = target

        def start(self):
            if self._target:
                self._target()

    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _FakeGraph())
    monkeypatch.setattr(threading, "Thread", _SyncDummyThread)

    # Set active workspace to User A's project directory so validate_submission passes
    proj_a = ProjectService.list(data["user_a"])["projects"][0]
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", proj_a["workspace_path"])

    # 1. Existing approval endpoints for pre-attached task A
    client = _as_user(data["user_a"], UserRole.DEVELOPER)
    assert client.get(f"/api/approvals/{data['app_a_id']}").status_code == 200
    assert client.post(f"/api/approvals/{data['app_a_id']}/resolve", json={"status": "APPROVED"}).status_code == 200

    # 2. Real POST /api/coding/run creates and attaches a NEW task before graph execution
    run_resp = client.post("/api/coding/run", json={"instruction": "Add health endpoint"})
    assert run_resp.status_code == 200, run_resp.text
    created_task_id = run_resp.json()["task_id"]
    assert created_task_id != data["task_a_id"]

    # Ownership association must exist BEFORE graph.invoke runs
    assert len(scope_at_graph_start) == 1
    assert scope_at_graph_start[0]["project_id"] == proj_a["project_id"]

    # 3. Same owner can poll status, diagnosis, report, and resolve using the RETURNED task_id
    assert client.get(f"/api/coding/{created_task_id}").status_code == 200
    assert client.get(f"/api/coding/{created_task_id}/diagnosis").status_code == 200
    assert client.get(f"/api/coding/{created_task_id}/report").status_code == 200
    assert client.post(f"/api/coding/{created_task_id}/resolve", json={"approved": True}).status_code == 200

    # 4. User B (even DEVELOPER) cannot access or resolve User A's newly created coding task
    client_b = _as_user(data["user_b"], UserRole.DEVELOPER)
    assert client_b.get(f"/api/coding/{created_task_id}").status_code == 404
    assert client_b.get(f"/api/coding/{created_task_id}/diagnosis").status_code == 404
    assert client_b.get(f"/api/coding/{created_task_id}/report").status_code == 404
    assert client_b.post(f"/api/coding/{created_task_id}/resolve", json={"approved": True}).status_code == 404


def test_coding_run_rejects_without_active_project(monkeypatch):
    user_id = f"u-noproj-{uuid4().hex[:6]}"
    started = []
    monkeypatch.setattr(CodingService, "start_coding_task", lambda **kw: started.append(kw))
    client = _as_user(user_id, UserRole.USER)

    resp = client.post("/api/coding/run", json={"instruction": "Build something"})
    assert resp.status_code == 409
    assert started == []


def test_coding_run_rejects_foreign_project_id_before_task_creation(isolated_users_with_approvals, monkeypatch):
    data = isolated_users_with_approvals
    proj_b = ProjectService.list(data["user_b"])["projects"][0]
    created = []
    monkeypatch.setattr(CodingService, "start_coding_task", lambda **kw: created.append(kw))

    client_a = _as_user(data["user_a"], UserRole.USER)
    resp = client_a.post(
        "/api/coding/run",
        json={"instruction": "Build something", "project_id": proj_b["project_id"]},
    )
    assert resp.status_code == 404
    assert created == []


def test_coding_service_does_not_start_graph_if_attach_fails(isolated_users_with_approvals, monkeypatch):
    from backend.app.services import coding_service as coding_service_mod

    data = isolated_users_with_approvals
    proj_a = ProjectService.list(data["user_a"])["projects"][0]
    graph_called = []

    def _boom(*args, **kwargs):
        raise RuntimeError("attach failed")

    monkeypatch.setattr(ProjectService, "attach_task", _boom)
    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: graph_called.append(True))

    with pytest.raises(RuntimeError, match="attach failed"):
        CodingService.start_coding_task(
            instruction="Should fail before graph",
            sync=False,
            project_id=proj_a["project_id"],
            owner_id=data["user_a"],
        )

    assert graph_called == []
