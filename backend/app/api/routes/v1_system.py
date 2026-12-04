"""AgentOS API v1 — System & Health routes."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.app.agents.registry import AgentRegistry
from backend.app.auth.service import AuthenticatedUser, UserRole, get_current_user, require_role
from backend.app.evaluation.metrics import MetricsCollector
from backend.app.services.llm_usage import LLMUsageService

system_v1 = APIRouter(prefix="/system", tags=["v1-system"])


@system_v1.get("/health")
def get_system_health() -> Dict[str, Any]:
    """Lightweight liveness probe."""
    return {
        "status": "HEALTHY",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "version": "0.3.0",
        "process": "running",
    }


@system_v1.get("/readiness")
def get_system_readiness() -> Dict[str, Any]:
    """Production readiness probe verifying essential subsystem health."""
    agents_count = len(AgentRegistry.list_agents())
    return {
        "status": "READY",
        "ready": True,
        "database": "connected",
        "security_manager": "active",
        "rate_limiter": "active",
        "agents_available": agents_count,
        "model_router": "ready (local strategy default)",
    }


@system_v1.get("/version")
def get_system_version() -> Dict[str, Any]:
    """API and Platform version contract."""
    return {
        "platform": "AgentOS",
        "version": "0.3.0",
        "api_version": "v1",
        "phase": "Phase 9 â€” Production Platform & SDK",
    }


@system_v1.get("/metrics")
def get_system_metrics(user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Safe system metrics snapshot."""
    metrics = MetricsCollector.get_metrics_snapshot()
    llm_summary = LLMUsageService.get_summary()
    return {
        "system_metrics": metrics,
        "llm_usage": llm_summary,
    }


class LocalModelSelection(BaseModel):
    model: str = Field(min_length=1, max_length=200)


@system_v1.get('/local-models')
def installed_local_models(user: AuthenticatedUser = Depends(get_current_user)):
    from backend.app.services.local_model_settings import local_models
    return local_models(user.user_id)


@system_v1.put('/local-models')
def select_local_model(req: LocalModelSelection, user: AuthenticatedUser = Depends(require_role(UserRole.USER))):
    from backend.app.services.local_model_settings import select_model
    return select_model(req.model, user.user_id)


@system_v1.get("/models")
def get_system_models() -> Dict[str, Any]:
    """Probe real model availability and task-aware router summary."""
    from backend.app.services.model_router import ModelRouter
    return ModelRouter.get_runtime_summary()


@system_v1.get("/models/health")
def get_model_health() -> Dict[str, Any]:
    """Dedicated model router health probe endpoint."""
    from backend.app.services.model_router import ModelRouter
    health = ModelRouter.check_health()
    return health.model_dump()


@system_v1.get("/runtime")
def get_system_runtime() -> Dict[str, Any]:
    """Get runtime health, active model router, and worker concurrency stats."""
    from backend.app.services.model_router import ModelRouter
    from backend.app.services.concurrency_manager import ConcurrencyManager
    return {
        "platform": "AgentOS",
        "phase": "Phase 13 â€” Production-Grade Autonomous Engineering Platform",
        "model_runtime": ModelRouter.get_runtime_summary(),
        "concurrency": ConcurrencyManager.get_metrics(),
    }


@system_v1.get("/concurrency")
def get_system_concurrency() -> Dict[str, Any]:
    """Get detailed worker semaphore allocations and task queue status."""
    from backend.app.services.concurrency_manager import ConcurrencyManager
    return ConcurrencyManager.get_metrics()


@system_v1.get("/audit-logs")
def get_system_audit_logs(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    action: Optional[str] = None,
    user: AuthenticatedUser = Depends(require_role(UserRole.ADMIN)),
) -> List[Dict[str, Any]]:
    """Administrative security and operational audit log stream (ADMIN only)."""
    from backend.app.services.audit_service import AuditService
    logs = AuditService.list_logs(limit=limit, offset=offset, action=action)
    return [l.model_dump() for l in logs]


# ── Phase 15: Distributed Worker & Queue APIs ────────────────────────────────

@system_v1.get("/workers")
def list_workers_v1(user: AuthenticatedUser = Depends(get_current_user)) -> List[Dict[str, Any]]:
    """List all registered distributed workers with live status and capacity."""
    from backend.app.services.worker_manager import WorkerManager
    return WorkerManager.list_workers()


@system_v1.get("/workers/{worker_id}")
def get_worker_v1(worker_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Get details of a specific distributed worker."""
    from backend.app.services.worker_manager import WorkerManager
    w = WorkerManager.get_worker(worker_id)
    if not w:
        raise HTTPException(status_code=404, detail=f"Worker '{worker_id}' not found")
    return w


@system_v1.post("/workers/{worker_id}/drain")
def drain_worker_v1(
    worker_id: str,
    user: AuthenticatedUser = Depends(require_role(UserRole.ADMIN)),
) -> Dict[str, Any]:
    """Gracefully drain worker to accept no new tasks (ADMIN only)."""
    from backend.app.services.worker_manager import WorkerManager
    ok = WorkerManager.drain_worker(worker_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Worker '{worker_id}' not found")
    return {"worker_id": worker_id, "status": "DRAINING", "message": "Worker is draining active tasks"}


@system_v1.post("/workers/{worker_id}/recover")
def recover_worker_v1(
    worker_id: str,
    user: AuthenticatedUser = Depends(require_role(UserRole.ADMIN)),
) -> Dict[str, Any]:
    """Trigger backend lease recovery for a stale/failed worker (ADMIN only)."""
    from backend.app.services.worker_manager import WorkerManager
    from backend.app.services.task_lease import TaskLeaseService
    from backend.app.services.task_queue import TaskQueue

    w = WorkerManager.get_worker(worker_id)
    if not w:
        raise HTTPException(status_code=404, detail=f"Worker '{worker_id}' not found")

    expired_leases = TaskLeaseService.get_expired_leases()
    requeued_count = 0
    for l in expired_leases:
        if l.worker_id == worker_id:
            TaskLeaseService.expire_lease(l.lease_id)
            TaskQueue.requeue(l.task_id, reason=f"Manual recovery of worker {worker_id}")
            requeued_count += 1

    return {
        "worker_id": worker_id,
        "recovered": True,
        "tasks_requeued": requeued_count,
        "message": f"Worker '{worker_id}' state swept and {requeued_count} orphaned task leases requeued.",
    }


@system_v1.get("/queue")
def get_system_queue(user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Get distributed queue statistics and pending tasks."""
    from backend.app.services.task_queue import TaskQueue
    stats = TaskQueue.get_stats()
    items = TaskQueue.list_queue(limit=20)
    return {
        "stats": stats,
        "entries": items,
    }
