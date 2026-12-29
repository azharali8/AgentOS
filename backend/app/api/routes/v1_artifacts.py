"""AgentOS API v1 — Artifacts routes."""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException

from backend.app.auth.service import AuthenticatedUser, get_current_user

artifacts_v1 = APIRouter(prefix="/artifacts", tags=["v1-artifacts"])


@artifacts_v1.get("/{artifact_id}")
def get_artifact(artifact_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> Dict[str, Any]:
    """Retrieve single artifact with cryptographic SHA-256 integrity verification."""
    from backend.app.services.artifact_service import ArtifactService, ArtifactIntegrityError
    try:
        art = ArtifactService.get(artifact_id)
        if not art:
            raise HTTPException(status_code=404, detail=f"Artifact '{artifact_id}' not found")
        from backend.app.services.task_access_service import TaskAccessService
        TaskAccessService.require_task_access(art.task_id, user)
        return art.model_dump()
    except ArtifactIntegrityError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
