"""AgentOS API v1 — Agents routes."""

from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.app.agents.registry import AgentRegistry
from backend.app.agents.supervisor import SupervisorAgent
from backend.app.auth.service import AuthenticatedUser, UserRole, get_current_user
from backend.app.evaluation.agent_profiler import AgentProfiler
from backend.app.models.multi_agent import AgentDefinition, AgentType, SubTask
from backend.app.security.rate_limit import RateLimiter

agents_v1 = APIRouter(prefix="/agents", tags=["v1-agents"])


@agents_v1.get("", response_model=List[AgentDefinition])
def list_agents_v1(user: AuthenticatedUser = Depends(get_current_user)) -> List[AgentDefinition]:
    """List all registered specialized agents with capability metadata."""
    return AgentRegistry.list_agents()


@agents_v1.get("/{agent_id}", response_model=AgentDefinition)
def get_agent_v1(agent_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> AgentDefinition:
    """Look up an agent definition by identifier."""
    agent = AgentRegistry.get(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")
    return agent


@agents_v1.get("/{agent_id}/status")
def get_agent_status_v1(agent_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Check availability and status of a specialized agent."""
    agent = AgentRegistry.get(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")
    return {
        "agent_id": agent_id,
        "name": agent.name,
        "status": "available",
        "risk_level": agent.risk_level,
        "max_concurrency": agent.max_concurrency,
    }


@agents_v1.get("/{agent_id}/capabilities")
def get_agent_capabilities_v1(agent_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> List[str]:
    """Get explicit capabilities supported by this agent."""
    agent = AgentRegistry.get(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")
    return [c.value for c in agent.capabilities]


@agents_v1.get("/{agent_id}/metrics")
def get_agent_metrics_v1(agent_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Fetch empirical performance metrics for an agent."""
    agent = AgentRegistry.get(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")
    profile = AgentProfiler.get_profile(agent.agent_type)
    return profile.model_dump()


class AgentInvokeRequestV1(BaseModel):
    instruction: str = Field(..., min_length=3)
    task_id: Optional[str] = None
    target_files: List[str] = Field(default_factory=list)
    context: Dict[str, Any] = Field(default_factory=dict)


@agents_v1.post("/{agent_id}/invoke")
def invoke_agent_v1(
    agent_id: str,
    req: AgentInvokeRequestV1,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    """
    Invoke a specialized agent directly under Supervisor execution boundaries.
    Enforces that cybersecurity agent requires ADMIN role.
    """
    RateLimiter.check_rate_limit(f"agent_invoke:{user.user_id}")
    agent = AgentRegistry.get(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")

    # NON-NEGOTIABLE RBAC: Cybersecurity is ADMIN ONLY
    if agent.agent_type == AgentType.CYBERSECURITY:
        if user.role != UserRole.ADMIN:
            raise HTTPException(status_code=403, detail="ADMIN role required to invoke CYBERSECURITY agent")

    task_id = req.task_id or f"inv-{uuid.uuid4().hex[:8]}"

    # Execute through Supervisor subtask routing
    supervisor = SupervisorAgent()
    subtask = SubTask(
        task_id=task_id,
        subtask_id=f"st-{uuid.uuid4().hex[:6]}",
        description=req.instruction,
        assigned_agent=agent.agent_type,
        target_files=req.target_files,
        input_data=req.context,
    )

    result = supervisor.execute_subtask(subtask)

    return {
        "status": result.status.value if hasattr(result.status, "value") else str(result.status),
        "agent": agent.name,
        "task_id": task_id,
        "summary": result.summary,
        "evidence": result.evidence,
        "tokens_used": result.tokens_used,
        "duration_seconds": result.duration_seconds,
        "error": result.error,
    }
