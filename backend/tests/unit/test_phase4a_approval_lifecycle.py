"""
Phase 4A TDD regression tests for atomic approval resolution, multi-approval
safety, v1 duplicate-resume prevention, and entry-point consistency.

Uses real persisted SQLite records (never mocks the approval transaction).
"""

from __future__ import annotations

import threading
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app.auth.service import AuthenticatedUser, UserRole, get_current_user
from backend.app.config.settings import settings
from backend.app.db.database import get_db_session
from backend.app.db.models import ApprovalModel, EventModel
from backend.app.main import app
from backend.app.models.approval import ApprovalRequest, ApprovalStatus
from backend.app.models.task import TaskRequest, TaskStatus
from backend.app.models.tool import RiskLevel
from backend.app.security.approval import ApprovalManager
from backend.app.services import multi_agent_service as multi_agent_service_mod
from backend.app.services.multi_agent_service import MultiAgentService
from backend.app.services.project_service import ProjectService
from backend.app.services.task_service import TaskService


def _create_approval(task_id: str, approval_id: str | None = None, step_id: str = "step-1") -> str:
    aid = approval_id or f"appr-{uuid4().hex[:10]}"
    req = ApprovalRequest(
        approval_id=aid,
        task_id=task_id,
        step_id=step_id,
        tool_name="patch.apply",
        operation="apply",
        arguments_hash="test-hash",
        arguments_summary={"files": ["main.py"]},
        risk_level=RiskLevel.HIGH,
        reason="Approval needed",
    )
    return ApprovalManager.request_approval(req)


def _as_user(user_id: str, role: UserRole) -> TestClient:
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        user_id=user_id, username=user_id, role=role
    )
    return TestClient(app)


# ── A. Atomic ApprovalManager resolution ────────────────────────────────────

def test_approval_manager_first_wins_second_loses_and_unrelated_untouched():
    task = TaskService.create_task(TaskRequest(instruction="Atomic test"))
    aid_1 = _create_approval(task.task_id)
    aid_2 = _create_approval(task.task_id, step_id="step-2")

    assert ApprovalManager.resolve_approval(aid_1, ApprovalStatus.APPROVED, reason="ok", resolved_by="dev-1") is True
    assert ApprovalManager.resolve_approval(aid_1, ApprovalStatus.REJECTED, reason="late", resolved_by="dev-2") is False

    a1 = ApprovalManager.get_approval(aid_1)
    a2 = ApprovalManager.get_approval(aid_2)
    assert a1 is not None and a1.status == ApprovalStatus.APPROVED and a1.resolved_by == "dev-1"
    assert a2 is not None and a2.status == ApprovalStatus.PENDING


def test_approval_manager_concurrent_separate_sessions_exactly_one_winner():
    task = TaskService.create_task(TaskRequest(instruction="Concurrent resolve"))
    aid = _create_approval(task.task_id)

    barrier = threading.Barrier(2)
    results: list[bool] = []
    lock = threading.Lock()

    def _worker(reviewer: str):
        barrier.wait(timeout=5)
        won = ApprovalManager.resolve_approval(aid, ApprovalStatus.APPROVED, resolved_by=reviewer)
        with lock:
            results.append(won)

    t1 = threading.Thread(target=_worker, args=("dev-a",))
    t2 = threading.Thread(target=_worker, args=("dev-b",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert sorted(results) == [False, True]


def test_approval_manager_wrong_task_id_does_not_resolve():
    task_a = TaskService.create_task(TaskRequest(instruction="Task A"))
    task_b = TaskService.create_task(TaskRequest(instruction="Task B"))
    aid_a = _create_approval(task_a.task_id)

    assert ApprovalManager.resolve_approval(
        aid_a, ApprovalStatus.APPROVED, resolved_by="dev", task_id=task_b.task_id
    ) is False
    assert ApprovalManager.get_approval(aid_a).status == ApprovalStatus.PENDING


# ── B. MultiAgentService approval persistence & safety ──────────────────────

def test_multi_agent_resume_persists_approval_decision(monkeypatch):
    task = TaskService.create_task(TaskRequest(instruction="MA approve"))
    TaskService.update_task_status(task.task_id, TaskStatus.WAITING_APPROVAL)
    aid = _create_approval(task.task_id)

    class _FakeSnap:
        next = ()
        values = {}

    class _FakeGraph:
        def invoke(self, cmd, config=None):
            return {"task_id": task.task_id, "status": "COMPLETED", "final_response": "done"}

        def get_state(self, config):
            return _FakeSnap()

    monkeypatch.setattr(multi_agent_service_mod, "get_multi_agent_graph", lambda: _FakeGraph())

    result = MultiAgentService.resume_approval(task.task_id, approved=True, resolved_by="dev-1")
    assert result.status == TaskStatus.COMPLETED
    assert ApprovalManager.get_approval(aid).status == ApprovalStatus.APPROVED


def test_multi_agent_resume_missing_approval_fails_safely(monkeypatch):
    task = TaskService.create_task(TaskRequest(instruction="MA no approval"))
    TaskService.update_task_status(task.task_id, TaskStatus.WAITING_APPROVAL)

    monkeypatch.setattr(
        multi_agent_service_mod,
        "get_multi_agent_graph",
        lambda: pytest.fail("graph must not resume without pending approval"),
    )

    with pytest.raises(ValueError, match="pending approval"):
        MultiAgentService.resume_approval(task.task_id, approved=True)


def test_multi_agent_resume_multiple_pending_approvals_requires_approval_id(monkeypatch):
    task = TaskService.create_task(TaskRequest(instruction="MA multi approval"))
    TaskService.update_task_status(task.task_id, TaskStatus.WAITING_APPROVAL)
    aid_1 = _create_approval(task.task_id, step_id="s1")
    aid_2 = _create_approval(task.task_id, step_id="s2")

    monkeypatch.setattr(
        multi_agent_service_mod,
        "get_multi_agent_graph",
        lambda: pytest.fail("graph must not pick arbitrary pending approval"),
    )

    with pytest.raises(ValueError, match="Multiple pending approvals"):
        MultiAgentService.resume_approval(task.task_id, approved=True)

    assert ApprovalManager.get_approval(aid_1).status == ApprovalStatus.PENDING
    assert ApprovalManager.get_approval(aid_2).status == ApprovalStatus.PENDING


def test_multi_agent_resume_failure_preserves_approved_decision_and_fails_task(monkeypatch):
    task = TaskService.create_task(TaskRequest(instruction="MA resume boom"))
    TaskService.update_task_status(task.task_id, TaskStatus.WAITING_APPROVAL)
    aid = _create_approval(task.task_id)

    class _BoomGraph:
        def invoke(self, cmd, config=None):
            raise RuntimeError("graph crashed on resume")

    monkeypatch.setattr(multi_agent_service_mod, "get_multi_agent_graph", lambda: _BoomGraph())

    result = MultiAgentService.resume_approval(task.task_id, approved=True, approval_id=aid, resolved_by="dev-1")
    assert result.status == TaskStatus.FAILED
    assert "graph crashed on resume" in (result.error or "")
    # Human decision remains persisted; never reverted.
    assert ApprovalManager.get_approval(aid).status == ApprovalStatus.APPROVED


# ── C. v1 approval route duplicate-resume prevention ────────────────────────

def test_v1_resolve_approval_concurrent_only_one_resumes_and_one_event(tmp_path, monkeypatch):
    owner = f"u-v1-{uuid4().hex[:6]}"
    ws = tmp_path / "ws_v1"
    ws.mkdir()
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)

    proj = ProjectService.register(ws, "V1 Concurrency", owner)
    task = TaskService.create_task(TaskRequest(instruction="Concurrent v1 approval"))
    ProjectService.attach_task(task.task_id, proj["project_id"], None, owner, "Concurrent v1 approval")
    TaskService.update_task_status(task.task_id, TaskStatus.WAITING_APPROVAL)
    aid = _create_approval(task.task_id)

    resume_calls = []
    resume_lock = threading.Lock()

    def _fake_resume(task_id, approved=True, **kwargs):
        with resume_lock:
            resume_calls.append((task_id, approved, kwargs))
        return TaskService.get_task(task_id)

    monkeypatch.setattr(MultiAgentService, "resume_approval", _fake_resume)

    try:
        client = _as_user(owner, UserRole.DEVELOPER)
        barrier = threading.Barrier(2)
        statuses: list[int] = []
        status_lock = threading.Lock()

        def _hit():
            barrier.wait(timeout=5)
            resp = client.post(f"/api/v1/approvals/{aid}/resolve", json={"approved": True, "reason": "ship"})
            with status_lock:
                statuses.append(resp.status_code)

        t1 = threading.Thread(target=_hit)
        t2 = threading.Thread(target=_hit)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        assert sorted(statuses) == [200, 409]
        assert len(resume_calls) == 1
        assert resume_calls[0][2].get("already_resolved") is True

        with get_db_session() as session:
            events = session.query(EventModel).filter(
                EventModel.task_id == task.task_id,
                EventModel.event_type == "APPROVAL_RESOLVED",
            ).all()
            assert len(events) == 1
    finally:
        app.dependency_overrides.clear()


# ── D. Voice path avoids double resolution ──────────────────────────────────

def test_voice_resolve_approval_passes_already_resolved_once(monkeypatch):
    from backend.app.voice.agent.command_router import AgentOSCommandGateway

    task = TaskService.create_task(TaskRequest(instruction="Voice approve"))
    TaskService.update_task_status(task.task_id, TaskStatus.WAITING_APPROVAL)
    aid = _create_approval(task.task_id)

    seen_kwargs = []
    monkeypatch.setattr(
        MultiAgentService,
        "resume_approval",
        lambda task_id, approved=True, **kw: seen_kwargs.append(kw) or TaskService.get_task(task_id),
    )

    res = AgentOSCommandGateway.resolve_approval(aid, approved=True, user_id="dev-voice", user_role="DEVELOPER")
    assert res["status"] == "ok"
    assert len(seen_kwargs) == 1
    assert seen_kwargs[0].get("already_resolved") is True
    assert seen_kwargs[0].get("approval_id") == aid


# ── E. Finding 1 — already_resolved=True verification ──────────────────────

@pytest.mark.parametrize("case", ["pending", "missing_id", "nonexistent", "wrong_task", "mismatch_approve", "mismatch_reject"])
def test_multi_agent_already_resolved_rejects_invalid_state(case, monkeypatch):
    task = TaskService.create_task(TaskRequest(instruction=f"AR invalid {case}"))
    other = TaskService.create_task(TaskRequest(instruction="Other task"))
    TaskService.update_task_status(task.task_id, TaskStatus.WAITING_APPROVAL)

    monkeypatch.setattr(
        multi_agent_service_mod,
        "get_multi_agent_graph",
        lambda: pytest.fail("graph must never execute for invalid already_resolved"),
    )

    aid = None
    approved = True
    if case == "pending":
        aid = _create_approval(task.task_id)
    elif case == "nonexistent":
        aid = f"appr-missing-{uuid4().hex[:8]}"
    elif case == "wrong_task":
        aid = _create_approval(other.task_id)
        ApprovalManager.resolve_approval(aid, ApprovalStatus.APPROVED, resolved_by="dev")
    elif case == "mismatch_approve":
        aid = _create_approval(task.task_id)
        ApprovalManager.resolve_approval(aid, ApprovalStatus.APPROVED, resolved_by="dev")
        approved = False
    elif case == "mismatch_reject":
        aid = _create_approval(task.task_id)
        ApprovalManager.resolve_approval(aid, ApprovalStatus.REJECTED, resolved_by="dev")
        approved = True

    with pytest.raises(ValueError):
        MultiAgentService.resume_approval(
            task.task_id,
            approved=approved,
            approval_id=aid,
            already_resolved=True,
        )


def test_multi_agent_already_resolved_valid_matching_resumes(monkeypatch):
    task = TaskService.create_task(TaskRequest(instruction="AR valid"))
    TaskService.update_task_status(task.task_id, TaskStatus.WAITING_APPROVAL)
    aid = _create_approval(task.task_id)
    assert ApprovalManager.resolve_approval(aid, ApprovalStatus.APPROVED, resolved_by="dev-match") is True

    class _FakeSnap:
        next = ()
        values = {}

    class _FakeGraph:
        def invoke(self, cmd, config=None):
            return {"task_id": task.task_id, "status": "COMPLETED", "final_response": "ok"}

        def get_state(self, config):
            return _FakeSnap()

    monkeypatch.setattr(multi_agent_service_mod, "get_multi_agent_graph", lambda: _FakeGraph())

    res = MultiAgentService.resume_approval(task.task_id, approved=True, approval_id=aid, already_resolved=True)
    assert res.status == TaskStatus.COMPLETED


# ── F. Finding 2 — CodingService approval persistence & concurrency ────────

def test_coding_resume_persists_approval_and_rejects_invalid_cases(monkeypatch):
    from backend.app.services import coding_service as coding_service_mod
    from backend.app.services.coding_service import CodingService

    # 1. Completed approval persists APPROVED
    t_ok = TaskService.create_task(TaskRequest(instruction="Coding approve"))
    TaskService.update_task_status(t_ok.task_id, TaskStatus.WAITING_APPROVAL)
    aid_ok = _create_approval(t_ok.task_id)

    class _OkGraph:
        def invoke(self, cmd, config=None):
            return {"task_id": t_ok.task_id, "final_status": "COMPLETED", "final_response": "patched"}

    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _OkGraph())
    res_ok = CodingService.resume_approval(t_ok.task_id, approved=True, resolved_by="dev-coder")
    assert res_ok.status == TaskStatus.COMPLETED
    app_ok = ApprovalManager.get_approval(aid_ok)
    assert app_ok.status == ApprovalStatus.APPROVED and app_ok.resolved_by == "dev-coder"

    # 2. Rejected approval persists REJECTED
    t_rej = TaskService.create_task(TaskRequest(instruction="Coding reject"))
    TaskService.update_task_status(t_rej.task_id, TaskStatus.WAITING_APPROVAL)
    aid_rej = _create_approval(t_rej.task_id)

    class _RejGraph:
        def invoke(self, cmd, config=None):
            return {"task_id": t_rej.task_id, "final_status": "FAILED", "error": "Rejected"}

    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _RejGraph())
    res_rej = CodingService.resume_approval(t_rej.task_id, approved=False, resolved_by="dev-rej")
    assert res_rej.status == TaskStatus.FAILED
    assert ApprovalManager.get_approval(aid_rej).status == ApprovalStatus.REJECTED

    # 3. Zero pending approvals fails without graph invoke
    t_none = TaskService.create_task(TaskRequest(instruction="Coding no approval"))
    TaskService.update_task_status(t_none.task_id, TaskStatus.WAITING_APPROVAL)
    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: pytest.fail("must not invoke"))
    with pytest.raises(ValueError, match="pending approval"):
        CodingService.resume_approval(t_none.task_id, approved=True)

    # 4. Multiple pending approvals fail safely
    t_multi = TaskService.create_task(TaskRequest(instruction="Coding multi approval"))
    TaskService.update_task_status(t_multi.task_id, TaskStatus.WAITING_APPROVAL)
    a1 = _create_approval(t_multi.task_id, step_id="c1")
    a2 = _create_approval(t_multi.task_id, step_id="c2")
    with pytest.raises(ValueError, match="Multiple pending approvals"):
        CodingService.resume_approval(t_multi.task_id, approved=True)
    assert ApprovalManager.get_approval(a1).status == ApprovalStatus.PENDING
    assert ApprovalManager.get_approval(a2).status == ApprovalStatus.PENDING

    # 5. Wrong-task approval ID rejected
    with pytest.raises(ValueError):
        CodingService.resume_approval(t_none.task_id, approved=True, approval_id=a1)


def test_coding_resume_concurrent_single_winner(monkeypatch):
    from backend.app.services import coding_service as coding_service_mod
    from backend.app.services.coding_service import CodingService

    task = TaskService.create_task(TaskRequest(instruction="Coding concurrent"))
    TaskService.update_task_status(task.task_id, TaskStatus.WAITING_APPROVAL)
    _create_approval(task.task_id)

    invokes = []
    lock = threading.Lock()

    class _CountingGraph:
        def invoke(self, cmd, config=None):
            with lock:
                invokes.append(True)
            return {"task_id": task.task_id, "final_status": "COMPLETED", "final_response": "ok"}

    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _CountingGraph())

    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def _run(who: str):
        barrier.wait(timeout=5)
        try:
            CodingService.resume_approval(task.task_id, approved=True, resolved_by=who)
            with lock:
                outcomes.append("won")
        except ValueError:
            with lock:
                outcomes.append("lost")

    t1 = threading.Thread(target=_run, args=("dev-1",))
    t2 = threading.Thread(target=_run, args=("dev-2",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert sorted(outcomes) == ["lost", "won"]
    assert len(invokes) == 1


# ── G. Finding 3 — reviewer attribution restored ───────────────────────────

def test_reviewer_identity_persisted_on_multi_agent_coding_and_task_runtime(tmp_path, monkeypatch):
    from backend.app.services import coding_service as coding_service_mod
    from backend.app.services.task_runtime import TaskRuntime

    owner = f"dev-attr-{uuid4().hex[:6]}"
    ws = tmp_path / "ws_attr"
    ws.mkdir()
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    proj = ProjectService.register(ws, "Attribution", owner)

    class _FakeSnap:
        next = ()
        values = {}

    class _FakeGraph:
        def invoke(self, cmd, config=None):
            return {"status": "COMPLETED", "final_status": "COMPLETED", "final_response": "ok"}

        def get_state(self, config):
            return _FakeSnap()

    monkeypatch.setattr(multi_agent_service_mod, "get_multi_agent_graph", lambda: _FakeGraph())
    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _FakeGraph())

    try:
        client = _as_user(owner, UserRole.DEVELOPER)

        # Multi-agent HTTP route
        t_ma = TaskService.create_task(TaskRequest(instruction="MA attr"))
        ProjectService.attach_task(t_ma.task_id, proj["project_id"], None, owner, "MA attr")
        TaskService.update_task_status(t_ma.task_id, TaskStatus.WAITING_APPROVAL)
        aid_ma = _create_approval(t_ma.task_id)
        assert client.post(f"/api/multi-agent/{t_ma.task_id}/resolve", json={"approved": True}).status_code == 200
        assert ApprovalManager.get_approval(aid_ma).resolved_by == owner

        # Coding HTTP route
        t_co = TaskService.create_task(TaskRequest(instruction="Coding attr"))
        ProjectService.attach_task(t_co.task_id, proj["project_id"], None, owner, "Coding attr")
        TaskService.update_task_status(t_co.task_id, TaskStatus.WAITING_APPROVAL)
        aid_co = _create_approval(t_co.task_id)
        assert client.post(f"/api/coding/{t_co.task_id}/resolve", json={"approved": True}).status_code == 200
        assert ApprovalManager.get_approval(aid_co).resolved_by == owner

        # TaskRuntime with explicit actor
        t_tr = TaskService.create_task(TaskRequest(instruction="TR attr"))
        TaskService.update_task_status(t_tr.task_id, TaskStatus.WAITING_APPROVAL)
        aid_tr = _create_approval(t_tr.task_id)
        TaskRuntime.resume_task(t_tr.task_id, user_id="runtime-dev")
        assert ApprovalManager.get_approval(aid_tr).resolved_by == "runtime-dev"
    finally:
        app.dependency_overrides.clear()
