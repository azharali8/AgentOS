"""
Phase 1 regression tests for centralized TaskAccessService and v1 API security:
- Missing tasks return 404 for every role (including ADMIN).
- Non-ADMIN users receive 404 for unscoped tasks across v1 task, approval,
  artifact, event-stream, and implementation-report endpoints.
- Cross-user project-scoped access returns 404 (including /trace and /worker).
- GET /api/v1/tasks derives ownership from ConversationTaskModel ->
  ConversationModel -> ProjectModel, never from task_metadata["project_owner"].
- POST /api/v1/tasks/{task_id}/resume enforces DEVELOPER role when status is
  WAITING_APPROVAL without breaking ordinary USER resume for PAUSED tasks.
- TaskResult has no user_id attribute (confirming dead getattr checks).
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.app.auth.service import AuthService, AuthenticatedUser, UserRole, get_current_user
from backend.app.config.settings import settings
from backend.app.db.database import get_db_session
from backend.app.db.models import TaskModel
from backend.app.main import app
from backend.app.models.approval import ApprovalRequest, ApprovalStatus
from backend.app.models.task import TaskRequest, TaskResult, TaskStatus
from backend.app.models.tool import RiskLevel
from backend.app.security.approval import ApprovalManager
from backend.app.services.artifact_service import ArtifactService, ArtifactType
from backend.app.services.event_service import EventService
from backend.app.services.multi_agent_service import MultiAgentService
from backend.app.services.project_service import ProjectService
from backend.app.services.task_queue import TaskQueue
from backend.app.services.task_service import TaskService


@pytest.fixture(autouse=True)
def _enable_auth_and_restore_overrides(monkeypatch):
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    previous = dict(app.dependency_overrides)
    yield
    app.dependency_overrides.clear()
    app.dependency_overrides.update(previous)


@pytest.fixture()
def v1_security_ctx(tmp_path, monkeypatch):
    user_a = f"u-v1-a-{uuid4().hex[:6]}"
    user_b = f"u-v1-b-{uuid4().hex[:6]}"
    admin_id = f"u-v1-admin-{uuid4().hex[:6]}"

    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws_a))
    proj_a = ProjectService.register(ws_a, "V1 Proj A", user_a)
    task_a = TaskService.create_task(TaskRequest(instruction="User A task"))
    ProjectService.attach_task(task_a.task_id, proj_a["project_id"], None, user_a, "User A task")
    TaskService.set_final_response(task_a.task_id, "done a")
    EventService.record_event(task_a.task_id, "TASK_CREATED", payload={"ok": True})
    art_a = ArtifactService.save(task_a.task_id, "coding", ArtifactType.FINAL_SUMMARY, {"summary": "a"})
    appr_a_id = f"appr-v1-a-{uuid4().hex[:6]}"
    ApprovalManager.request_approval(
        ApprovalRequest(
            approval_id=appr_a_id,
            task_id=task_a.task_id,
            step_id="s1",
            tool_name="patch.apply",
            operation="apply",
            arguments_hash="h" * 64,
            arguments_summary={"files": ["a.py"]},
            risk_level=RiskLevel.HIGH,
            reason="Approve A",
            status=ApprovalStatus.PENDING,
        )
    )
    TaskQueue.enqueue(task_a.task_id)

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws_b))
    proj_b = ProjectService.register(ws_b, "V1 Proj B", user_b)
    task_b = TaskService.create_task(TaskRequest(instruction="User B task"))
    ProjectService.attach_task(task_b.task_id, proj_b["project_id"], None, user_b, "User B task")
    TaskService.set_final_response(task_b.task_id, "done b")
    EventService.record_event(task_b.task_id, "TASK_CREATED", payload={"ok": True})
    art_b = ArtifactService.save(task_b.task_id, "coding", ArtifactType.FINAL_SUMMARY, {"summary": "b"})
    appr_b_id = f"appr-v1-b-{uuid4().hex[:6]}"
    ApprovalManager.request_approval(
        ApprovalRequest(
            approval_id=appr_b_id,
            task_id=task_b.task_id,
            step_id="s1",
            tool_name="patch.apply",
            operation="apply",
            arguments_hash="b" * 64,
            arguments_summary={"files": ["b.py"]},
            risk_level=RiskLevel.HIGH,
            reason="Approve B",
            status=ApprovalStatus.PENDING,
        )
    )
    TaskQueue.enqueue(task_b.task_id)

    # Unscoped task (no ConversationTaskModel link)
    unscoped = TaskService.create_task(TaskRequest(instruction="Unscoped legacy task"))
    TaskService.set_final_response(unscoped.task_id, "legacy done")
    EventService.record_event(unscoped.task_id, "TASK_CREATED", payload={"legacy": True})
    art_unscoped = ArtifactService.save(unscoped.task_id, "coding", ArtifactType.FINAL_SUMMARY, {"summary": "legacy"})
    appr_unscoped_id = f"appr-v1-u-{uuid4().hex[:6]}"
    ApprovalManager.request_approval(
        ApprovalRequest(
            approval_id=appr_unscoped_id,
            task_id=unscoped.task_id,
            step_id="s1",
            tool_name="patch.apply",
            operation="apply",
            arguments_hash="u" * 64,
            arguments_summary={"files": ["u.py"]},
            risk_level=RiskLevel.HIGH,
            reason="Approve U",
            status=ApprovalStatus.PENDING,
        )
    )
    TaskQueue.enqueue(unscoped.task_id)

    # Unscoped task with spoofed task_metadata["project_owner"] = user_a
    spoofed = TaskService.create_task(TaskRequest(instruction="Spoofed metadata task"))
    with get_db_session() as db:
        row = db.get(TaskModel, spoofed.task_id)
        row.task_metadata = {"project_owner": user_a}

    # Waiting-approval task owned by user_a
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws_a))
    waiting_task = TaskService.create_task(TaskRequest(instruction="Waiting approval task"))
    ProjectService.attach_task(waiting_task.task_id, proj_a["project_id"], None, user_a, "Waiting approval task")
    TaskService.update_task_status(waiting_task.task_id, TaskStatus.WAITING_APPROVAL)

    # Paused task owned by user_a (non-approval resume)
    paused_task = TaskService.create_task(TaskRequest(instruction="Paused task"))
    ProjectService.attach_task(paused_task.task_id, proj_a["project_id"], None, user_a, "Paused task")
    TaskService.update_task_status(paused_task.task_id, TaskStatus.PAUSED)

    # Real session tokens for WebSocket auth tests
    token_a = f"tok-ws-a-{uuid4().hex[:8]}"
    token_b = f"tok-ws-b-{uuid4().hex[:8]}"
    token_admin = f"tok-ws-admin-{uuid4().hex[:8]}"
    AuthService.register_key(token_a, AuthenticatedUser(user_id=user_a, username=user_a, role=UserRole.USER))
    AuthService.register_key(token_b, AuthenticatedUser(user_id=user_b, username=user_b, role=UserRole.USER))
    AuthService.register_key(token_admin, AuthenticatedUser(user_id=admin_id, username=admin_id, role=UserRole.ADMIN))

    return {
        "user_a": user_a,
        "user_b": user_b,
        "admin_id": admin_id,
        "task_a": task_a.task_id,
        "task_b": task_b.task_id,
        "unscoped": unscoped.task_id,
        "spoofed": spoofed.task_id,
        "waiting_task": waiting_task.task_id,
        "paused_task": paused_task.task_id,
        "art_a": art_a.artifact_id,
        "art_b": art_b.artifact_id,
        "art_unscoped": art_unscoped.artifact_id,
        "appr_a": appr_a_id,
        "appr_b": appr_b_id,
        "appr_unscoped": appr_unscoped_id,
        "token_a": token_a,
        "token_b": token_b,
        "token_admin": token_admin,
        "missing": f"missing-{uuid4().hex[:12]}",
    }


def _as_user(user_id: str, role: UserRole) -> TestClient:
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        user_id=user_id, username=user_id, role=role
    )
    return TestClient(app)


# ── 1 & 2. /trace and /worker ───────────────────────────────────────────────

def test_v1_trace_and_worker_block_cross_user_and_unscoped_for_non_admin(v1_security_ctx):
    ctx = v1_security_ctx
    client_a = _as_user(ctx["user_a"], UserRole.DEVELOPER)

    assert client_a.get(f"/api/v1/tasks/{ctx['task_b']}/trace").status_code == 404
    assert client_a.get(f"/api/v1/tasks/{ctx['task_b']}/worker").status_code == 404
    assert client_a.get(f"/api/v1/tasks/{ctx['unscoped']}/trace").status_code == 404
    assert client_a.get(f"/api/v1/tasks/{ctx['unscoped']}/worker").status_code == 404

    # Owner can access own task's trace and worker
    assert client_a.get(f"/api/v1/tasks/{ctx['task_a']}/trace").status_code == 200
    assert client_a.get(f"/api/v1/tasks/{ctx['task_a']}/worker").status_code == 200

    # ADMIN can access existing unscoped task's trace and worker
    admin = _as_user(ctx["admin_id"], UserRole.ADMIN)
    assert admin.get(f"/api/v1/tasks/{ctx['unscoped']}/trace").status_code == 200
    assert admin.get(f"/api/v1/tasks/{ctx['unscoped']}/worker").status_code == 200


# ── 3. Task listing uses relational ownership (never metadata fallback) ─────

def test_v1_list_tasks_uses_relational_ownership_not_metadata(v1_security_ctx):
    ctx = v1_security_ctx
    client_a = _as_user(ctx["user_a"], UserRole.USER)
    resp = client_a.get("/api/v1/tasks?limit=100")
    assert resp.status_code == 200
    ids = {t["task_id"] for t in resp.json()}

    assert ctx["task_a"] in ids
    assert ctx["task_b"] not in ids
    assert ctx["unscoped"] not in ids
    assert ctx["spoofed"] not in ids  # metadata claims user_a, but no relational link

    # ADMIN sees unscoped tasks as well
    admin = _as_user(ctx["admin_id"], UserRole.ADMIN)
    admin_resp = admin.get("/api/v1/tasks?limit=100")
    assert admin_resp.status_code == 200
    admin_ids = {t["task_id"] for t in admin_resp.json()}
    assert ctx["unscoped"] in admin_ids


# ── 4. Individual task endpoints on unscoped & cross-user tasks ─────────────

@pytest.mark.parametrize(
    "method,suffix",
    [
        ("get", ""),
        ("get", "/status"),
        ("get", "/result"),
        ("get", "/events"),
        ("get", "/artifacts"),
        ("get", "/context"),
        ("get", "/implementation-report"),
        ("post", "/cancel"),
        ("post", "/pause"),
        ("post", "/resume"),
    ],
)
def test_v1_task_endpoints_return_404_for_unscoped_and_foreign_tasks(v1_security_ctx, method, suffix):
    ctx = v1_security_ctx
    client_a = _as_user(ctx["user_a"], UserRole.DEVELOPER)

    resp_unscoped = getattr(client_a, method)(f"/api/v1/tasks/{ctx['unscoped']}{suffix}")
    assert resp_unscoped.status_code == 404, f"{method} {suffix} unscoped -> {resp_unscoped.status_code}: {resp_unscoped.text}"

    resp_foreign = getattr(client_a, method)(f"/api/v1/tasks/{ctx['task_b']}{suffix}")
    assert resp_foreign.status_code == 404, f"{method} {suffix} foreign -> {resp_foreign.status_code}: {resp_foreign.text}"


# ── 5. Approval endpoints ───────────────────────────────────────────────────

def test_v1_approvals_isolate_unscoped_and_foreign_tasks(v1_security_ctx):
    ctx = v1_security_ctx
    client_a = _as_user(ctx["user_a"], UserRole.DEVELOPER)

    # List excludes unscoped and user_b approvals
    list_resp = client_a.get("/api/v1/approvals?limit=100")
    assert list_resp.status_code == 200
    appr_ids = {a["approval_id"] for a in list_resp.json()}
    assert ctx["appr_a"] in appr_ids
    assert ctx["appr_b"] not in appr_ids
    assert ctx["appr_unscoped"] not in appr_ids

    # Detail and resolve return 404 for unscoped and foreign approvals
    assert client_a.get(f"/api/v1/approvals/{ctx['appr_unscoped']}").status_code == 404
    assert client_a.get(f"/api/v1/approvals/{ctx['appr_b']}").status_code == 404
    assert client_a.post(f"/api/v1/approvals/{ctx['appr_unscoped']}/resolve", json={"approved": True}).status_code == 404
    assert client_a.post(f"/api/v1/approvals/{ctx['appr_b']}/resolve", json={"approved": True}).status_code == 404

    # USER role still receives 403 on owned approval resolve
    user_role_client = _as_user(ctx["user_a"], UserRole.USER)
    assert user_role_client.post(f"/api/v1/approvals/{ctx['appr_a']}/resolve", json={"approved": True}).status_code == 403

    # ADMIN can see unscoped approval in list and detail
    admin = _as_user(ctx["admin_id"], UserRole.ADMIN)
    admin_list = admin.get("/api/v1/approvals?limit=100")
    assert admin_list.status_code == 200
    assert ctx["appr_unscoped"] in {a["approval_id"] for a in admin_list.json()}
    assert admin.get(f"/api/v1/approvals/{ctx['appr_unscoped']}").status_code == 200


# ── 6. Artifact endpoint ────────────────────────────────────────────────────

def test_v1_artifact_blocks_unscoped_and_foreign_for_non_admin(v1_security_ctx):
    ctx = v1_security_ctx
    client_a = _as_user(ctx["user_a"], UserRole.DEVELOPER)

    assert client_a.get(f"/api/v1/artifacts/{ctx['art_a']}").status_code == 200
    assert client_a.get(f"/api/v1/artifacts/{ctx['art_b']}").status_code == 404
    assert client_a.get(f"/api/v1/artifacts/{ctx['art_unscoped']}").status_code == 404

    admin = _as_user(ctx["admin_id"], UserRole.ADMIN)
    assert admin.get(f"/api/v1/artifacts/{ctx['art_unscoped']}").status_code == 200


# ── 7. WebSocket event stream ───────────────────────────────────────────────

def test_v1_events_ws_blocks_unscoped_and_foreign_for_non_admin(v1_security_ctx):
    ctx = v1_security_ctx
    client = TestClient(app)

    with pytest.raises(WebSocketDisconnect) as exc_unscoped:
        with client.websocket_connect(f"/api/v1/events/stream/{ctx['unscoped']}?token={ctx['token_a']}"):
            pass
    assert exc_unscoped.value.code == 1008

    with pytest.raises(WebSocketDisconnect) as exc_foreign:
        with client.websocket_connect(f"/api/v1/events/stream/{ctx['task_b']}?token={ctx['token_a']}"):
            pass
    assert exc_foreign.value.code == 1008

    # Owner can connect
    with client.websocket_connect(f"/api/v1/events/stream/{ctx['task_a']}?token={ctx['token_a']}") as ws:
        assert ws.receive_json()["event_type"] == "STREAM_CONNECTED"


# ── 8. /resume approval RBAC ────────────────────────────────────────────────

def test_v1_resume_requires_developer_for_waiting_approval_only(v1_security_ctx, monkeypatch):
    ctx = v1_security_ctx
    called = []
    monkeypatch.setattr(
        MultiAgentService,
        "resume_approval",
        lambda task_id, approved=True, **kwargs: called.append((task_id, approved)) or TaskService.get_task(task_id),
    )

    # USER cannot resume an owned WAITING_APPROVAL task (403, resume_approval never called)
    user_client = _as_user(ctx["user_a"], UserRole.USER)
    resp = user_client.post(f"/api/v1/tasks/{ctx['waiting_task']}/resume")
    assert resp.status_code == 403
    assert called == []

    # USER CAN still resume an owned non-approval PAUSED task
    paused_resp = user_client.post(f"/api/v1/tasks/{ctx['paused_task']}/resume")
    assert paused_resp.status_code == 200, paused_resp.text

    # DEVELOPER owner CAN resume an owned WAITING_APPROVAL task
    dev_client = _as_user(ctx["user_a"], UserRole.DEVELOPER)
    dev_resp = dev_client.post(f"/api/v1/tasks/{ctx['waiting_task']}/resume")
    assert dev_resp.status_code == 200, dev_resp.text
    assert called == [(ctx["waiting_task"], True)]


# ── 9. Missing tasks return 404 for both ADMIN and non-ADMIN ───────────────

def test_v1_missing_task_returns_404_for_admin_and_user(v1_security_ctx):
    ctx = v1_security_ctx
    for role, uid in [(UserRole.ADMIN, ctx["admin_id"]), (UserRole.DEVELOPER, ctx["user_a"])]:
        client = _as_user(uid, role)
        assert client.get(f"/api/v1/tasks/{ctx['missing']}").status_code == 404
        assert client.get(f"/api/v1/tasks/{ctx['missing']}/trace").status_code == 404
        assert client.get(f"/api/v1/tasks/{ctx['missing']}/worker").status_code == 404
        assert client.get(f"/api/v1/tasks/{ctx['missing']}/implementation-report").status_code == 404


# ── 10. TaskResult has no user_id field ─────────────────────────────────────

def test_task_result_has_no_user_id_field():
    assert "user_id" not in TaskResult.model_fields
