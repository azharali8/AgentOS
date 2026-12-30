"""
AgentOS Phase 5 — Multi-Agent Service.

High-level application coordinator for initiating, tracking, and resuming multi-agent tasks.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, Optional

from langgraph.types import Command

try:
    from langgraph.errors import GraphInterrupt
except ImportError:
    GraphInterrupt = Exception  # type: ignore

from backend.app.config.settings import settings
from backend.app.models.task import TaskRequest, TaskResult, TaskStatus
from backend.app.services.task_service import TaskService
from backend.app.workflows.multi_agent_state import MultiAgentState
from backend.app.workflows.multi_agent_workflow import get_multi_agent_graph

logger = logging.getLogger("agentos.multi_agent_service")

_active_multi_agent_states: Dict[str, MultiAgentState] = {}


class MultiAgentService:
    """Entry point for multi-agent task execution and resumption."""

    @staticmethod
    def start_task(
        instruction: str,
        idempotency_key: Optional[str] = None,
        sync: bool = False,
        task_id: Optional[str] = None,
        project_id: Optional[str] = None,
        owner_id: Optional[str] = None,
        fencing_token: Optional[int] = None,
        worker_id: Optional[str] = None,
    ) -> TaskResult:
        """Create task, attach project ownership if provided, and invoke multi-agent StateGraph."""
        if (project_id is None) != (owner_id is None):
            raise ValueError("Both project_id and owner_id must be provided together.")
        fence_kw = (
            {"fencing_token": fencing_token, "worker_id": worker_id}
            if (fencing_token is not None or worker_id is not None)
            else {}
        )

        task_req = TaskRequest(instruction=instruction)
        if task_id:
            task = TaskService.get_task(task_id)
            created = False
        else:
            task, created = TaskService.create_task_with_status(task_req, idempotency_key=idempotency_key)
        if task is None or task.user_request != instruction:
            raise ValueError("Execution must reference the existing task's instruction")
        task_id = task.task_id

        if project_id is not None and owner_id is not None:
            from backend.app.services.project_service import ProjectService
            existing_scope = ProjectService.task_scope(task_id)
            if existing_scope:
                # Fail closed if the existing task belongs to a different owner or project.
                owned_scope = ProjectService.task_scope(task_id, owner_id)
                if owned_scope.get("project_id") != project_id:
                    raise ValueError("Task is already attached to a different project.")
            else:
                if not created:
                    raise ValueError("Cannot attach an existing unscoped task to a project.")
                try:
                    ProjectService.attach_task(task_id, project_id, None, owner_id, instruction)
                except Exception as exc:
                    TaskService.set_error(task_id, f"Failed to attach task to project: {exc}", **fence_kw)
                    raise
                persisted_scope = ProjectService.task_scope(task_id, owner_id)
                if persisted_scope.get("project_id") != project_id:
                    TaskService.set_error(task_id, "Task ownership verification failed after attachment.", **fence_kw)
                    raise RuntimeError("Task ownership verification failed after attachment.")

        if task.status not in (TaskStatus.PENDING, TaskStatus.PLANNING, TaskStatus.RECOVERY_REQUIRED):
            return task

        TaskService.update_task_status(task_id, TaskStatus.PLANNING, **fence_kw)

        initial_state: MultiAgentState = {
            "task_id": task_id,
            "user_instruction": instruction,
            "thread_id": task_id,
            "status": "PLANNING",
            "iteration": 0,
            "subtasks": [],
            "completed_subtask_ids": [],
            "subtask_results": {},
        }

        graph = get_multi_agent_graph()
        config = {"configurable": {"thread_id": task_id}}

        def _run():
            try:
                from backend.app.llm.factory import get_llm_provider
                provider = get_llm_provider()
                selection = (task.metadata or {}).get('model_selection')
                if settings.LLM_PROVIDER.lower() == 'ollama' and selection:
                    from backend.app.services.cloud_model_pool import AUTO, AutoCloudProvider
                    from backend.app.llm.ollama import OllamaProvider
                    provider = AutoCloudProvider(task_id) if selection == AUTO else OllamaProvider(model=selection)
                if getattr(provider, 'model', None) != 'AGENTOS_AUTO':
                    provider.check_available()
                initial_state["selected_model"] = getattr(provider, "model", None)
                from backend.app.services.event_service import EventService
                EventService.record_event(task_id, "MODEL_SELECTED", payload={"model": initial_state["selected_model"]})
                TaskService.update_task_status(task_id, TaskStatus.EXECUTING, **fence_kw)
                snap = graph.get_state(config)
                if snap is not None and (getattr(snap, "next", None) or getattr(snap, "tasks", None)):
                    interrupts = [i for t in (getattr(snap, "tasks", None) or ()) for i in getattr(t, "interrupts", ())]
                    if interrupts or any("approval" in n for n in (getattr(snap, "next", None) or ())):
                        is_capacity = any(
                            isinstance(getattr(i, "value", None), dict) and i.value.get("kind") == "cloud_capacity"
                            for i in interrupts
                        )
                        TaskService.update_task_status(
                            task_id,
                            TaskStatus.PAUSED if is_capacity else TaskStatus.WAITING_APPROVAL,
                            **fence_kw,
                        )
                        return
                    # Existing mid-graph checkpoint: resume from checkpoint rather than restarting fresh.
                    result_state = graph.invoke(None, config=config)
                else:
                    result_state = graph.invoke(initial_state, config=config)
                _active_multi_agent_states[task_id] = result_state

                MultiAgentService._persist_outcome(task_id, result_state, graph, config, **fence_kw)
            except GraphInterrupt as exc:
                try:
                    snap = graph.get_state(config)
                    if snap and snap.values:
                        _active_multi_agent_states[task_id] = dict(snap.values)
                except Exception:
                    pass
                TaskService.update_task_status(task_id, TaskStatus.PAUSED if "cloud_capacity" in str(exc) else TaskStatus.WAITING_APPROVAL, **fence_kw)
                logger.info("Multi-agent task %s paused for approval: %s", task_id, exc)
            except Exception as exc:
                logger.error("Multi-agent task %s error: %s", task_id, exc, exc_info=True)
                TaskService.set_error(task_id, str(exc), **fence_kw)

        if sync:
            _run()
            return TaskService.get_task(task_id)

        thread = threading.Thread(target=_run, daemon=True, name=f"multi-agent-{task_id[:8]}")
        thread.start()
        return TaskService.get_task(task_id)

    @staticmethod
    def resume_approval(
        task_id: str,
        approved: bool = True,
        approval_id: Optional[str] = None,
        resolved_by: str = "system",
        reason: str = "",
        already_resolved: bool = False,
    ) -> Optional[TaskResult]:
        """Resume an interrupted multi-agent graph waiting for human approval."""
        terminal_statuses = (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED)
        existing = TaskService.get_task(task_id)
        if existing is None or existing.status in terminal_statuses:
            return existing

        from backend.app.security.approval import ApprovalManager
        ApprovalManager.claim_or_verify_for_task(
            task_id=task_id,
            approved=approved,
            approval_id=approval_id,
            resolved_by=resolved_by,
            reason=reason,
            already_resolved=already_resolved,
        )

        graph = get_multi_agent_graph()
        config = {"configurable": {"thread_id": task_id}}

        TaskService.update_task_status(task_id, TaskStatus.EXECUTING)
        try:
            result_state = graph.invoke(
                Command(resume={"approved": approved}),
                config=config,
            )
            _active_multi_agent_states[task_id] = result_state

            MultiAgentService._persist_outcome(task_id, result_state, graph, config)
        except Exception as exc:
            logger.error("Error resuming multi-agent task %s: %s", task_id, exc, exc_info=True)
            current = TaskService.get_task(task_id)
            if current is not None and current.status not in terminal_statuses:
                TaskService.set_error(task_id, str(exc))

        return TaskService.get_task(task_id)

    @staticmethod
    def resume_capacity(task_id: str, selection: str):
        graph = get_multi_agent_graph()
        config = {'configurable': {'thread_id': task_id}}
        snapshot = graph.get_state(config)
        interrupts = [i for t in (snapshot.tasks or ()) for i in getattr(t, 'interrupts', ())]
        if not any(isinstance(i.value, dict) and i.value.get('kind') == 'cloud_capacity' for i in interrupts):
            raise ValueError('Task is not paused for cloud capacity')
        from backend.app.db.database import get_db_session
        from backend.app.db.models import TaskModel
        with get_db_session() as db:
            claimed = db.query(TaskModel).filter(TaskModel.task_id == task_id, TaskModel.status == TaskStatus.PAUSED.value).update({'status': TaskStatus.EXECUTING.value})
            if claimed != 1:
                raise ValueError('Task is already resuming or is no longer paused')
        try:
            result = graph.invoke(Command(resume={'model_selection': selection}), config=config)
            _active_multi_agent_states[task_id] = result
            MultiAgentService._persist_outcome(task_id, result, graph, config)
        except Exception as exc:
            logger.exception("Failed to resume model checkpoint for %s", task_id)
            current = TaskService.get_task(task_id)
            if current and current.status != TaskStatus.CANCELLED:
                TaskService.set_error(task_id, str(exc))
        return TaskService.get_task(task_id)

    @staticmethod
    def _persist_outcome(task_id, state, graph, config, fencing_token: Optional[int] = None, worker_id: Optional[str] = None):
        fence_kw = (
            {"fencing_token": fencing_token, "worker_id": worker_id}
            if (fencing_token is not None or worker_id is not None)
            else {}
        )
        current = TaskService.get_task(task_id)
        if current and current.status == TaskStatus.CANCELLED:
            return
        snapshot = graph.get_state(config)
        if state.get("__interrupt__") or (snapshot and any("approval" in n for n in snapshot.next)):
            is_capacity = any(getattr(i, 'value', {}).get('kind') == 'cloud_capacity' for i in state.get('__interrupt__', []) if isinstance(getattr(i, 'value', None), dict))
            TaskService.update_task_status(task_id, TaskStatus.PAUSED if is_capacity else TaskStatus.WAITING_APPROVAL, **fence_kw)
            return
        status = state.get("status", "FAILED")
        if status == "COMPLETED":
            TaskService.set_final_response(task_id, state.get("final_response", ""), **fence_kw)
        elif status in ("CANCELLED", "PAUSED", "WAITING_APPROVAL"):
            TaskService.update_task_status(task_id, TaskStatus(status), **fence_kw)
        else:
            TaskService.set_error(task_id, state.get("error") or state.get("final_response") or "Supervisor execution failed", **fence_kw)
        # Reservations protect only workspace-dependent live/checkpointed work.
        # Terminal outcomes must release explicitly; WAITING_APPROVAL/PAUSED are
        # deliberately retained by the blocker state checks.
        current = TaskService.get_task(task_id)
        if current and current.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
            from backend.app.services.workspace_transition import release_workspace_task
            release_workspace_task(task_id)

    @staticmethod
    def get_state(task_id: str) -> Optional[MultiAgentState]:
        """Get live or checkpointed multi-agent state."""
        if task_id in _active_multi_agent_states:
            return _active_multi_agent_states[task_id]
        graph = get_multi_agent_graph()
        config = {"configurable": {"thread_id": task_id}}
        snap = graph.get_state(config)
        if snap and snap.values:
            return snap.values
        return None

    @staticmethod
    def get_report(task_id: str) -> Optional[Dict[str, Any]]:
        state = MultiAgentService.get_state(task_id)
        if state:
            return {
                "task_id": task_id,
                "user_instruction": state.get("user_instruction", ""),
                "status": state.get("status", "COMPLETED"),
                "subtasks_count": len(state.get("subtasks", [])),
                "completed_count": len(state.get("completed_subtask_ids", [])),
                "aggregated_results": state.get("aggregated_results", {}),
                "final_response": state.get("final_response", ""),
            }
        return None
