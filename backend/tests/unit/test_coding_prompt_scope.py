"""Deterministic regression tests for scoped test generation in coding prompts."""

import json

import pytest

from backend.app.agents.specialized import CodingAgent
from backend.app.config.settings import settings
from backend.app.models.multi_agent import AgentType, SubTask
from backend.app.services.task_decomposer import MULTI_AGENT_DECOMPOSE_PROMPT, TaskDecomposer


class _CaptureLLM:
    def __init__(self, response: str):
        self.prompts: list[str] = []
        self._response = response

    def generate(self, prompt: str, **kwargs) -> str:
        self.prompts.append(prompt)
        return self._response


def _make_coding_llm(files: list[dict[str, str]]) -> _CaptureLLM:
    return _CaptureLLM(json.dumps({"files": files}))


def _parse_coding_context(prompt: str) -> dict:
    assert prompt.startswith("CODING_CHANGES_PROMPT:")
    return json.loads(prompt.split("CONTEXT_JSON:\n", 1)[1].split("\nRESPONSE_SCHEMA:\n", 1)[0])


def test_decompose_prompt_does_not_mandate_tests_for_coding_worker():
    assert "coding (write implementation AND tests)" not in MULTI_AGENT_DECOMPOSE_PROMPT
    assert "testing (RUN" in MULTI_AGENT_DECOMPOSE_PROMPT or "testing (" in MULTI_AGENT_DECOMPOSE_PROMPT
    assert "only when" in MULTI_AGENT_DECOMPOSE_PROMPT.lower()
    assert "original user request" in MULTI_AGENT_DECOMPOSE_PROMPT.lower()


def test_heuristic_fallback_simple_create_does_not_append_tests(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(tmp_path))
    (tmp_path / "README.md").write_text("# Demo\n")
    decomposer = TaskDecomposer(llm_provider=_CaptureLLM("{}"))
    subtasks = decomposer._heuristic_fallback(
        "now create main.py file in which you have to write a code for simple CLI chatbot",
        task_id="t-simple",
    )
    coding = [s for s in subtasks if s.assigned_agent == AgentType.CODING]
    testing = [s for s in subtasks if s.assigned_agent == AgentType.TESTING]
    assert len(coding) == 1
    assert "Include executable tests" not in coding[0].description
    # Testing worker remains in the decomposition workflow.
    assert len(testing) == 1
    assert testing[0].dependencies == [coding[0].subtask_id]


def test_heuristic_fallback_explicit_tests_preserved(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(tmp_path))
    (tmp_path / "README.md").write_text("# Demo\n")
    decomposer = TaskDecomposer(llm_provider=_CaptureLLM("{}"))
    subtasks = decomposer._heuristic_fallback(
        "Create main.py and write unit tests for it.",
        task_id="t-tests",
    )
    coding = [s for s in subtasks if s.assigned_agent == AgentType.CODING]
    testing = [s for s in subtasks if s.assigned_agent == AgentType.TESTING]
    assert len(coding) == 1
    assert "unit tests" in coding[0].description.lower()
    assert len(testing) == 1


def test_coding_prompt_does_not_unconditionally_require_tests(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(tmp_path))
    llm = _make_coding_llm([{"path": "main.py", "content": "print('hi')\n"}])
    agent = CodingAgent(llm_provider=llm)
    subtask = SubTask(
        task_id="t-1",
        subtask_id="2",
        description="Create main.py for a simple CLI chatbot.",
        assigned_agent=AgentType.CODING,
        target_files=["main.py"],
    )
    patch = agent.formulate_patch(
        subtask,
        diagnosis_evidence={"user_instruction": "Create main.py for a simple CLI chatbot."},
    )
    assert [f.relative_path for f in patch.files] == ["main.py"]
    prompt = llm.prompts[0]
    assert "Include new files and tests needed by the instruction." not in prompt
    assert f"Limit changes to {settings.MAX_PATCH_FILES} files and {settings.MAX_PATCH_LINES} diff lines." in prompt
    assert "Preserve existing test assertions, test functions, fixture decorators, and imports from the real application." in prompt
    assert "Return each file exactly once." in prompt


def test_auto_generated_subtask_description_does_not_force_require_tests(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(tmp_path))
    (tmp_path / "main.py").write_text("VALUE = 1\n")
    llm = _make_coding_llm([{"path": "main.py", "content": "VALUE = 2\n"}])
    agent = CodingAgent(llm_provider=llm)
    subtask = SubTask(
        task_id="t-2",
        subtask_id="2",
        description="Coding: Write the implementation and tests for the simple CLI chatbot.",
        assigned_agent=AgentType.CODING,
        target_files=["main.py"],
    )
    # Original user request did NOT ask for tests; must not fail require_tests validation.
    patch = agent.formulate_patch(
        subtask,
        diagnosis_evidence={"user_instruction": "now create main.py file for simple CLI chatbot"},
    )
    assert [f.relative_path for f in patch.files] == ["main.py"]
    ctx = _parse_coding_context(llm.prompts[0])
    assert ctx["original_user_request"] == "now create main.py file for simple CLI chatbot"


def test_explicit_user_test_request_still_enforces_require_tests(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(tmp_path))
    (tmp_path / "main.py").write_text("VALUE = 1\n")
    llm = _make_coding_llm([{"path": "main.py", "content": "VALUE = 2\n"}])
    agent = CodingAgent(llm_provider=llm)
    subtask = SubTask(
        task_id="t-3",
        subtask_id="2",
        description="Update main.py",
        assigned_agent=AgentType.CODING,
        target_files=["main.py"],
    )
    with pytest.raises(ValueError, match="Include a test_"):
        agent.formulate_patch(
            subtask,
            diagnosis_evidence={"user_instruction": "Update main.py and write unit tests for it."},
        )


def test_existing_test_project_keeps_testing_workflow_and_does_not_mandate_new_tests(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(tmp_path))
    (tmp_path / "main.py").write_text("VALUE = 1\n")
    (tmp_path / "test_main.py").write_text("from main import VALUE\ndef test_val():\n    assert VALUE == 1\n")
    llm = _make_coding_llm([{"path": "main.py", "content": "VALUE = 2\n"}])
    agent = CodingAgent(llm_provider=llm)
    subtask = SubTask(
        task_id="t-4",
        subtask_id="2",
        description="Update VALUE to 2 in main.py",
        assigned_agent=AgentType.CODING,
        target_files=["main.py"],
    )
    patch = agent.formulate_patch(
        subtask,
        diagnosis_evidence={"user_instruction": "Update VALUE to 2 in main.py"},
    )
    assert [f.relative_path for f in patch.files] == ["main.py"]
    assert "Include new files and tests needed by the instruction." not in llm.prompts[0]
    assert "Preserve existing test assertions" in llm.prompts[0]
