"""
Phase 2B regression tests for consolidating legacy API task ownership
enforcement onto TaskAccessService.

Covers:
- Legacy /api/tasks list uses relational ownership (never metadata fallback)
- Missing tasks return 404 for every role including ADMIN across legacy APIs
- Unscoped tasks are 404 for non-ADMIN when AUTH_ENABLED=True, allowed for ADMIN
  and in AUTH_ENABLED=False single-user dev mode
- Cross-user project-scoped access returns 404
- Role authorization (DEVELOPER on resolve) remains at the route boundary
- Listing endpoints avoid N+1 per-row ProjectService.task_scope queries
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app.auth.service import AuthenticatedUser, UserRole, get_current_user
from backend.app.config.settings import settings
from backend.app.db.database import get_db_session
from backend.app.db.models import TaskModel
from backend.app.main import app
from backend.app.models.approval import ApprovalRequest, ApprovalStatus
from backend.app.models.task import TaskRequest, TaskStatus
from backend.app.models.tool import RiskLevel
from backend.app.security.approval import ApprovalManager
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
def legacy_ctx(tmp_path, monkeypatch):
    user_a = f"u-leg-a-{uuid4().hex[:6]}"
    user_b = f"u-leg-b-{uuid4().hex[:6]}"
    admin_id = f"u-leg-admin-{uuid4().hex[:6]}"

    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws_a))
    proj_a = ProjectService.register(ws_a, "Legacy Proj A", user_a)
    task_a = TaskService.create_task(TaskRequest(instruction="Legacy task A"))
    ProjectService.attach_task(task_a.task_id, proj_a["project_id"], None, user_a, "Legacy task A")
    appr_a_id = f"appr-leg-a-{uuid4().hex[:6]}"
    ApprovalManager.request_approval(
        ApprovalRequest(
            approval_id=appr_a_id,
            task_id=task_a.task_id,
            step_id="s1",
            tool_name="patch.apply",
            operation="apply",
            arguments_hash="a" * 64,
            arguments_summary={"files": ["a.py"]},
            risk_level=RiskLevel.HIGH,
            reason="Approve A",
            status=ApprovalStatus.PENDING,
        )
    )

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws_b))
    proj_b = ProjectService.register(ws_b, "Legacy Proj B", user_b)
    task_b = TaskService.create_task(TaskRequest(instruction="Legacy task B"))
    ProjectService.attach_task(task_b.task_id, proj_b["project_id"], None, user_b, "Legacy task B")
    appr_b_id = f"appr-leg-b-{uuid4().hex[:6]}"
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

    unscoped = TaskService.create_task(TaskRequest(instruction="Legacy unscoped task"))
    appr_unscoped_id = f"appr-leg-u-{uuid4().hex[:6]}"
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

    # Unscoped task with spoofed JSON metadata claiming user_a owns it
    spoofed = TaskService.create_task(TaskRequest(instruction="Spoofed legacy metadata task"))
    with get_db_session() as db:
        row = db.get(TaskModel, spoofed.task_id)
        row.task_metadata = {"project_owner": user_a}

    return {
        "user_a": user_a,
        "user_b": user_b,
        "admin_id": admin_id,
        "task_a": task_a.task_id,
        "task_b": task_b.task_id,
        "unscoped": unscoped.task_id,
        "spoofed": spoofed.task_id,
        "appr_a": appr_a_id,
        "appr_b": appr_b_id,
        "appr_unscoped": appr_unscoped_id,
        "missing": f"missing-{uuid4().hex[:12]}",
    }


def _as_user(user_id: str, role: UserRole) -> TestClient:
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        user_id=user_id, username=user_id, role=role
    )
    return TestClient(app)


def test_legacy_tasks_list_uses_relational_ownership_not_metadata(legacy_ctx):
    ctx = legacy_ctx
    client_a = _as_user(ctx["user_a"], UserRole.USER)
    resp = client_a.get("/api/tasks?limit=100")
    assert resp.status_code == 200
    ids = {t["task_id"] for t in resp.json()}

    assert ctx["task_a"] in ids
    assert ctx["task_b"] not in ids
    assert ctx["unscoped"] not in ids
    assert ctx["spoofed"] not in ids

    # ADMIN sees unscoped tasks in listing too
    admin = _as_user(ctx["admin_id"], UserRole.ADMIN)
    admin_resp = admin.get("/api/tasks?limit=100")
    assert admin_resp.status_code == 200
    assert ctx["unscoped"] in {t["task_id"] for t in admin_resp.json()}


def test_legacy_tasks_missing_and_unscoped_access(legacy_ctx):
    ctx = legacy_ctx
    client_a = _as_user(ctx["user_a"], UserRole.USER)
    assert client_a.get(f"/api/tasks/{ctx['task_a']}").status_code == 200
    assert client_a.get(f"/api/tasks/{ctx['task_b']}").status_code == 404
    assert client_a.get(f"/api/tasks/{ctx['unscoped']}").status_code == 404
    assert client_a.get(f"/api/tasks/{ctx['missing']}").status_code == 404

    admin = _as_user(ctx["admin_id"], UserRole.ADMIN)
    assert admin.get(f"/api/tasks/{ctx['unscoped']}").status_code == 200
    assert admin.get(f"/api/tasks/{ctx['missing']}").status_code == 404


def test_legacy_multi_agent_missing_task_404_for_admin_and_dev_mode(legacy_ctx, monkeypatch):
    ctx = legacy_ctx
    admin = _as_user(ctx["admin_id"], UserRole.ADMIN)
    resumed = []
    monkeypatch.setattr(
        MultiAgentService,
        "resume_approval",
        lambda task_id, approved=True: resumed.append(task_id) or TaskService.get_task(task_id),
    )

    # Even ADMIN gets 404 on nonexistent task (messages & resolve must not proceed)
    assert admin.get(f"/api/multi-agent/{ctx['missing']}/messages").status_code == 404
    assert admin.post(f"/api/multi-agent/{ctx['missing']}/resolve", json={"approved": True}).status_code == 404
    assert resumed == []

    # Non-ADMIN gets 404 on unscoped task
    client_a = _as_user(ctx["user_a"], UserRole.DEVELOPER)
    assert client_a.get(f"/api/multi-agent/{ctx['unscoped']}/messages").status_code == 404

    # Single-user dev mode (AUTH_ENABLED=False) preserves unscoped access
    monkeypatch.setattr(settings, "AUTH_ENABLED", False)
    app.dependency_overrides.pop(get_current_user, None)
    assert TestClient(app).get(f"/api/multi-agent/{ctx['unscoped']}/messages").status_code == 200


def test_legacy_approvals_and_dashboard_avoid_per_row_task_scope(legacy_ctx, monkeypatch):
    ctx = legacy_ctx
    calls = []
    real_task_scope = ProjectService.task_scope
    monkeypatch.setattr(
        ProjectService,
        "task_scope",
        lambda *a, **kw: calls.append(a) or real_task_scope(*a, **kw),
    )

    client_a = _as_user(ctx["user_a"], UserRole.DEVELOPER)

    approvals_resp = client_a.get("/api/approvals?limit=100")
    assert approvals_resp.status_code == 200
    appr_ids = {a["approval_id"] for a in approvals_resp.json()}
    assert ctx["appr_a"] in appr_ids
    assert ctx["appr_b"] not in appr_ids
    assert ctx["appr_unscoped"] not in appr_ids

    dash_resp = client_a.get("/api/dashboard/approvals")
    assert dash_resp.status_code == 200
    dash_ids = {a["approval_id"] for a in dash_resp.json()}
    assert ctx["appr_a"] in dash_ids
    assert ctx["appr_b"] not in dash_ids
    assert ctx["appr_unscoped"] not in dash_ids

    overview_resp = client_a.get("/api/dashboard/overview")
    assert overview_resp.status_code == 200
    assert "metrics" in overview_resp.json()
    assert "approvals_pending" in overview_resp.json()

    # Batch relational filtering via TaskAccessService does not call task_scope per row
    assert calls == []
