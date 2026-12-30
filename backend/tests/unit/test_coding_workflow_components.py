"""
Unit and integration tests for Phase 4 autonomous software engineering workflow.
"""

from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest

from backend.app.agents.failure_analyzer import FailureAnalyzerAgent
from backend.app.agents.investigator import CodeInvestigatorAgent
from backend.app.agents.judge import ResultJudgeAgent
from backend.app.agents.task_classifier import TaskClassifierAgent
from backend.app.llm.mock import MockLLMProvider
from backend.app.models.coding import FailureInfo, JudgeVerdictType, TaskType
from backend.app.models.tool import ToolResult
from backend.app.services.coding_service import CodingService
from backend.app.services.test_service import TestService
from backend.app.workflows.coding_workflow import build_coding_graph


def test_failure_analyzer_deterministic_parsing():
    sample_pytest_output = (
        "============================= FAILURES =============================\n"
        "_____________________________ test_add _____________________________\n"
        "tests/test_calculator.py:6: in test_add\n"
        "    assert add(2, 3) == 5\n"
        "E   assert -1 == 5\n"
        "E    +  where -1 = add(2, 3)\n"
    )
    analyzer = FailureAnalyzerAgent()
    failures = analyzer.analyze(sample_pytest_output)
    assert len(failures) >= 1
    assert failures[0].test_name == "test_add"
    assert failures[0].file_path == "tests/test_calculator.py"
    assert failures[0].line_number == 6
    assert "assert -1 == 5" in failures[0].message


def test_code_investigator_symbol_gathering(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.app.config.settings.settings.WORKSPACE_ROOT", str(tmp_path))
    calc_file = tmp_path / "calculator.py"
    calc_file.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    import backend.app.services.workspace_service as ws
    def patched_validate(path_str):
        return (tmp_path / path_str).resolve()
    monkeypatch.setattr(ws.WorkspaceService, "validate_path", staticmethod(patched_validate))

    investigator = CodeInvestigatorAgent(llm_provider=MockLLMProvider())
    failure = FailureInfo(test_name="test_add", likely_files=["calculator.py"], message="assert -1 == 5")
    res = investigator.investigate([failure], instruction="Fix calculator add function")

    assert "calculator.py" in res.affected_files
    assert res.confidence >= 0.8


def test_result_judge_success_verdict():
    judge = ResultJudgeAgent()
    failures = [FailureInfo(test_name="test_add", message="assert -1 == 5")]
    post_test = {"exit_code": 0, "passed": True, "counts": {"passed": 1, "failed": 0}, "stdout": "1 passed"}
    verdict = judge.evaluate(failures, post_test)

    assert verdict.verdict == JudgeVerdictType.SUCCESS
    assert "test_add" in verdict.resolved_tests


def test_result_judge_regression_detection():
    judge = ResultJudgeAgent()
    failures = [FailureInfo(test_name="test_add", message="assert -1 == 5")]
    initial_test = {"exit_code": 1, "passed": False, "counts": {"passed": 2, "failed": 1}}
    post_test = {"exit_code": 1, "passed": False, "counts": {"passed": 0, "failed": 3}, "stdout": "3 failed"}

    verdict = judge.evaluate(failures, post_test, initial_test_data=initial_test)
    assert verdict.verdict == JudgeVerdictType.REGRESSION


def test_coding_workflow_graph_structure():
    workflow = build_coding_graph()
    assert workflow is not None
    compiled = workflow.compile()
    assert compiled is not None


def test_failure_analyzer_llm_fallback():
    mock_llm = MockLLMProvider()
    analyzer = FailureAnalyzerAgent(llm_provider=mock_llm)
    failures = analyzer.analyze("non standard error trace without pytest formatting")
    assert len(failures) >= 1
    assert failures[0].test_name == "test_add"


def test_investigator_fallback_when_symbols_empty(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.app.config.settings.settings.WORKSPACE_ROOT", str(tmp_path))
    investigator = CodeInvestigatorAgent(llm_provider=MockLLMProvider())
    failure = FailureInfo(test_name="test_missing", likely_files=["nonexistent.py"], message="error")
    res = investigator.investigate([failure], instruction="Fix issue")
    assert res is not None
    assert len(res.affected_files) >= 1


def test_result_judge_still_failing():
    judge = ResultJudgeAgent()
    failures = [FailureInfo(test_name="test_add", message="assert -1 == 5")]
    post_test = {"exit_code": 1, "passed": False, "counts": {"passed": 0, "failed": 1}, "stdout": "1 failed"}
    verdict = judge.evaluate(failures, post_test)
    assert verdict.verdict == JudgeVerdictType.STILL_FAILING


def test_result_judge_new_failure():
    mock_llm = MockLLMProvider()
    mock_llm.push_json({
        "verdict": "NEW_FAILURE",
        "reasoning": "Original bug fixed, but a new test failed.",
        "confidence": 0.95,
        "tests_passed": 1,
        "tests_failed": 1,
        "newly_failing_tests": ["test_sub"],
        "resolved_tests": ["test_add"],
    })
    judge = ResultJudgeAgent(llm_provider=mock_llm)
    failures = [FailureInfo(test_name="test_add", message="assert -1 == 5")]
    post_test = {
        "exit_code": 1,
        "passed": False,
        "counts": {"passed": 1, "failed": 1},
        "stdout": "FAILED test_other.py::test_sub - AssertionError",
    }
    verdict = judge.evaluate(failures, post_test)
    assert verdict.verdict == JudgeVerdictType.NEW_FAILURE
    assert "test_sub" in verdict.newly_failing_tests


def test_coding_api_endpoints():
    from fastapi.testclient import TestClient
    from backend.app.main import app

    client = TestClient(app)

    # 1. Test 404 for nonexistent task
    resp = client.get("/api/coding/nonexistent-task-id")
    assert resp.status_code == 404

    # 2. Test 404 for nonexistent diagnosis
    resp = client.get("/api/coding/nonexistent-task-id/diagnosis")
    assert resp.status_code == 404

    # 3. Test 404 for nonexistent report
    resp = client.get("/api/coding/nonexistent-task-id/report")
    assert resp.status_code == 404


def _seed_coding_approval(task_id: str) -> str:
    from backend.app.models.approval import ApprovalRequest
    from backend.app.models.tool import RiskLevel
    from backend.app.security.approval import ApprovalManager
    return ApprovalManager.request_approval(
        ApprovalRequest(
            approval_id=f"appr-{task_id[:8]}-test",
            task_id=task_id,
            step_id="apply_patch",
            tool_name="patch",
            operation="apply",
            arguments_hash="test-hash",
            arguments_summary={"files": ["main.py"]},
            risk_level=RiskLevel.HIGH,
            reason="Test approval",
        )
    )


def test_resume_approval_failed_result_stays_failed_without_set_final_response(monkeypatch):
    from backend.app.models.task import TaskRequest, TaskStatus
    from backend.app.services import coding_service as coding_service_mod
    from backend.app.services.coding_service import CodingService
    from backend.app.services.task_service import TaskService

    task = TaskService.create_task(TaskRequest(instruction="Fix failing build"))
    TaskService.update_task_status(task.task_id, TaskStatus.WAITING_APPROVAL)
    _seed_coding_approval(task.task_id)

    class _FailedGraph:
        def invoke(self, cmd, config=None):
            return {
                "task_id": task.task_id,
                "final_status": "FAILED",
                "error": "Patch verification failed: 2 tests failing",
                "final_response": "Verification failed",
            }

    final_response_calls = []
    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _FailedGraph())
    monkeypatch.setattr(
        TaskService,
        "set_final_response",
        lambda tid, resp: final_response_calls.append((tid, resp)),
    )

    result = CodingService.resume_approval(task.task_id, approved=True)

    assert final_response_calls == []
    assert result.status == TaskStatus.FAILED
    assert result.error == "Patch verification failed: 2 tests failing"
    assert result.final_response is None


def test_resume_approval_failed_result_uses_final_response_as_error_detail_when_error_missing(monkeypatch):
    from backend.app.models.task import TaskRequest, TaskStatus
    from backend.app.services import coding_service as coding_service_mod
    from backend.app.services.coding_service import CodingService
    from backend.app.services.task_service import TaskService

    task = TaskService.create_task(TaskRequest(instruction="Fix failing build without error key"))
    TaskService.update_task_status(task.task_id, TaskStatus.WAITING_APPROVAL)
    _seed_coding_approval(task.task_id)

    class _FailedGraphNoError:
        def invoke(self, cmd, config=None):
            return {
                "task_id": task.task_id,
                "final_status": "FAILED",
                "final_response": "Approval rejected by reviewer",
            }

    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _FailedGraphNoError())

    result = CodingService.resume_approval(task.task_id, approved=False)

    assert result.status == TaskStatus.FAILED
    assert result.error == "Approval rejected by reviewer"


def test_resume_approval_completed_result_persists_completed_and_response(monkeypatch):
    from backend.app.models.task import TaskRequest, TaskStatus
    from backend.app.services import coding_service as coding_service_mod
    from backend.app.services.coding_service import CodingService
    from backend.app.services.task_service import TaskService

    task = TaskService.create_task(TaskRequest(instruction="Fix calculator addition"))
    TaskService.update_task_status(task.task_id, TaskStatus.WAITING_APPROVAL)
    _seed_coding_approval(task.task_id)

    class _CompletedGraph:
        def invoke(self, cmd, config=None):
            return {
                "task_id": task.task_id,
                "final_status": "COMPLETED",
                "final_response": "All tests passed.",
            }

    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _CompletedGraph())

    result = CodingService.resume_approval(task.task_id, approved=True)

    assert result.status == TaskStatus.COMPLETED
    assert result.final_response == "All tests passed."
    assert result.completed_at is not None


@pytest.mark.parametrize("terminal_status", ["COMPLETED", "FAILED", "CANCELLED"])
def test_resume_approval_does_not_overwrite_existing_terminal_task(monkeypatch, terminal_status):
    from backend.app.models.task import TaskRequest, TaskStatus
    from backend.app.services import coding_service as coding_service_mod
    from backend.app.services.coding_service import CodingService
    from backend.app.services.task_service import TaskService

    status_enum = TaskStatus(terminal_status)
    task = TaskService.create_task(TaskRequest(instruction=f"Already {terminal_status}"))
    if status_enum == TaskStatus.COMPLETED:
        TaskService.set_final_response(task.task_id, "Original success")
    elif status_enum == TaskStatus.FAILED:
        TaskService.set_error(task.task_id, "Original failure")
    else:
        TaskService.update_task_status(task.task_id, status_enum)

    invoke_calls = []

    class _LateGraph:
        def invoke(self, cmd, config=None):
            invoke_calls.append(True)
            return {
                "task_id": task.task_id,
                "final_status": "FAILED" if status_enum == TaskStatus.COMPLETED else "COMPLETED",
                "final_response": "Late overwrite",
            }

    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _LateGraph())

    result = CodingService.resume_approval(task.task_id, approved=True)

    assert invoke_calls == []
    assert result.status == status_enum
    if status_enum == TaskStatus.COMPLETED:
        assert result.final_response == "Original success"
    elif status_enum == TaskStatus.FAILED:
        assert result.error == "Original failure"


def test_resume_approval_does_not_overwrite_task_cancelled_during_graph_invoke(monkeypatch):
    from backend.app.models.task import TaskRequest, TaskStatus
    from backend.app.services import coding_service as coding_service_mod
    from backend.app.services.coding_service import CodingService
    from backend.app.services.task_service import TaskService

    task = TaskService.create_task(TaskRequest(instruction="Cancelled mid-resume"))
    TaskService.update_task_status(task.task_id, TaskStatus.WAITING_APPROVAL)
    _seed_coding_approval(task.task_id)

    class _CancelledMidInvokeGraph:
        def invoke(self, cmd, config=None):
            TaskService.update_task_status(task.task_id, TaskStatus.CANCELLED)
            return {
                "task_id": task.task_id,
                "final_status": "COMPLETED",
                "final_response": "Should not overwrite CANCELLED",
            }

    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _CancelledMidInvokeGraph())

    result = CodingService.resume_approval(task.task_id, approved=True)

    assert result.status == TaskStatus.CANCELLED
    assert result.final_response is None


def test_start_coding_task_completed_result_persists_completed_and_response(monkeypatch):
    from backend.app.models.task import TaskStatus
    from backend.app.services import coding_service as coding_service_mod
    from backend.app.services.coding_service import CodingService

    class _FakeSnap:
        next = ()
        values = {}

    class _CompletedGraph:
        def invoke(self, state, config=None):
            return {
                "task_id": state["task_id"],
                "final_status": "COMPLETED",
                "final_response": "Implementation verified.",
            }

        def get_state(self, config):
            return _FakeSnap()

    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _CompletedGraph())

    result = CodingService.start_coding_task(instruction="Add helper function", sync=True)

    assert result.status == TaskStatus.COMPLETED
    assert result.final_response == "Implementation verified."
    assert result.completed_at is not None


def test_start_coding_task_failed_result_stays_failed_without_set_final_response(monkeypatch):
    from backend.app.models.task import TaskStatus
    from backend.app.services import coding_service as coding_service_mod
    from backend.app.services.coding_service import CodingService
    from backend.app.services.task_service import TaskService

    class _FakeSnap:
        next = ()
        values = {}

    class _FailedGraph:
        def invoke(self, state, config=None):
            return {
                "task_id": state["task_id"],
                "final_status": "FAILED",
                "error": "Test suite failed: 1 assertion error",
                "final_response": "Tests failed after patch.",
            }

        def get_state(self, config):
            return _FakeSnap()

    final_response_calls = []
    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _FailedGraph())
    monkeypatch.setattr(
        TaskService,
        "set_final_response",
        lambda tid, resp: final_response_calls.append((tid, resp)),
    )

    result = CodingService.start_coding_task(instruction="Fix failing tests", sync=True)

    assert final_response_calls == []
    assert result.status == TaskStatus.FAILED
    assert result.error == "Test suite failed: 1 assertion error"
    assert result.final_response is None


def test_start_coding_task_failed_result_uses_final_response_when_error_missing(monkeypatch):
    from backend.app.models.task import TaskStatus
    from backend.app.services import coding_service as coding_service_mod
    from backend.app.services.coding_service import CodingService

    class _FakeSnap:
        next = ()
        values = {}

    class _FailedGraphNoError:
        def invoke(self, state, config=None):
            return {
                "task_id": state["task_id"],
                "final_status": "FAILED",
                "final_response": "Verification could not complete",
            }

        def get_state(self, config):
            return _FakeSnap()

    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _FailedGraphNoError())

    result = CodingService.start_coding_task(instruction="Fix bug without error key", sync=True)

    assert result.status == TaskStatus.FAILED
    assert result.error == "Verification could not complete"
    assert result.final_response is None


@pytest.mark.parametrize("terminal_status", ["COMPLETED", "FAILED", "CANCELLED"])
def test_start_coding_task_late_completion_does_not_overwrite_terminal_task(monkeypatch, terminal_status):
    from backend.app.models.task import TaskStatus
    from backend.app.services import coding_service as coding_service_mod
    from backend.app.services.coding_service import CodingService
    from backend.app.services.task_service import TaskService

    status_enum = TaskStatus(terminal_status)

    class _FakeSnap:
        next = ()
        values = {}

    class _TerminalMidInvokeGraph:
        def invoke(self, state, config=None):
            tid = state["task_id"]
            if status_enum == TaskStatus.COMPLETED:
                TaskService.set_final_response(tid, "Original success")
            elif status_enum == TaskStatus.FAILED:
                TaskService.set_error(tid, "Original failure")
            else:
                TaskService.update_task_status(tid, TaskStatus.CANCELLED)
            return {
                "task_id": tid,
                "final_status": "FAILED" if status_enum == TaskStatus.COMPLETED else "COMPLETED",
                "final_response": "Late overwrite",
            }

        def get_state(self, config):
            return _FakeSnap()

    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _TerminalMidInvokeGraph())

    result = CodingService.start_coding_task(instruction=f"Becomes {terminal_status}", sync=True)

    assert result.status == status_enum
    if status_enum == TaskStatus.COMPLETED:
        assert result.final_response == "Original success"
    elif status_enum == TaskStatus.FAILED:
        assert result.error == "Original failure"
    else:
        assert result.final_response is None


def test_start_coding_task_exception_preserves_terminal_state_and_fails_active(monkeypatch):
    from backend.app.models.task import TaskStatus
    from backend.app.services import coding_service as coding_service_mod
    from backend.app.services.coding_service import CodingService
    from backend.app.services.task_service import TaskService

    class _RaiseAfterCancelGraph:
        def invoke(self, state, config=None):
            TaskService.update_task_status(state["task_id"], TaskStatus.CANCELLED)
            raise RuntimeError("boom after cancel")

    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _RaiseAfterCancelGraph())
    cancelled = CodingService.start_coding_task(instruction="Cancel then raise", sync=True)
    assert cancelled.status == TaskStatus.CANCELLED
    assert cancelled.error is None

    class _RaiseActiveGraph:
        def invoke(self, state, config=None):
            raise RuntimeError("boom while active")

    monkeypatch.setattr(coding_service_mod, "get_coding_graph", lambda: _RaiseActiveGraph())
    failed = CodingService.start_coding_task(instruction="Active raise", sync=True)
    assert failed.status == TaskStatus.FAILED
    assert failed.error == "boom while active"

