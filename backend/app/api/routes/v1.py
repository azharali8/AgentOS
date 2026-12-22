"""
AgentOS Phase 9 â€” API v1 Router Definition.

Binds unified v1 routes for:
- /api/v1/tasks
- /api/v1/agents
- /api/v1/intelligence
- /api/v1/evaluations
- /api/v1/system
- /api/v1/events
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.app.auth.service import UserRole, get_current_user, require_role, AuthenticatedUser, AuthService
from backend.app.auth.service import REGISTRATION_PASSWORD_MIN, REGISTRATION_PASSWORD_MAX, REGISTRATION_PASSWORD_MESSAGE, valid_registration_password
from backend.app.agents.registry import AgentRegistry
from backend.app.agents.supervisor import SupervisorAgent
from backend.app.models.multi_agent import AgentDefinition, AgentType, SubTask
from backend.app.models.task import TaskResult, TaskStatus
from backend.app.evaluation.agent_profiler import AgentProfiler
from backend.app.evaluation.benchmark import BenchmarkSuite
from backend.app.evaluation.adaptive_benchmarks import AdaptiveBenchmarkSuite
from backend.app.services.event_service import EventService
from backend.app.services.task_service import TaskService
from backend.app.security.approval import ApprovalManager
from backend.app.security.sensitive_files import is_sensitive_path

from backend.app.services.multi_agent_service import MultiAgentService
from backend.app.services.workspace_service import WorkspaceService
from backend.app.services.workspace_transition import (
    admit_workspace_task,
    release_workspace_task,
    require_idle_workspace,
    workspace_transition,
)
from backend.app.models.approval import ApprovalRequest, ApprovalResponse, ApprovalStatus
from backend.app.config.settings import settings

# Root v1 Router
v1_router = APIRouter(prefix="/api/v1")

# Sub-routers
workspace_v1 = APIRouter(prefix="/workspace", tags=["v1-workspace"])
intelligence_v1 = APIRouter(prefix="/intelligence", tags=["v1-intelligence"])

from backend.app.api.routes.v1_agents import agents_v1
from backend.app.api.routes.v1_approvals import approvals_v1
from backend.app.api.routes.v1_artifacts import artifacts_v1
from backend.app.api.routes.v1_auth import auth_v1
from backend.app.api.routes.v1_evaluations import evaluations_v1
from backend.app.api.routes.v1_events import events_v1
from backend.app.api.routes.v1_system import system_v1
from backend.app.api.routes.v1_tasks import get_task, tasks_v1


# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# 0. Authentication API
# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€




# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# 1. Unified Tasks API
# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# 2. Unified Agents API
# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€




# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# 3. System & Health API
# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€





# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# 4. Human-in-the-Loop Approvals API
# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€




# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# 5. Workspace Explorer API (Strict Path Security Enforced)
# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

@workspace_v1.get("/tree")
def get_workspace_tree(
    subpath: str = Query("", description="Relative path within workspace"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    """List directory contents safely within workspace bounds."""
    try:
        target_dir = WorkspaceService.validate_path(subpath)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if not target_dir.is_dir():
        raise HTTPException(status_code=400, detail="Target path is not a directory")

    items = []
    root = WorkspaceService.get_workspace_root()
    
    for entry in sorted(target_dir.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        rel_posix = entry.relative_to(root).as_posix()
        is_sensitive = is_sensitive_path(rel_posix)
        
        items.append({
            "name": entry.name,
            "path": rel_posix,
            "is_dir": entry.is_dir(),
            "size": entry.stat().st_size if entry.is_file() else 0,
            "is_sensitive": is_sensitive,
        })

    return {
        "root": root.name,
        "current_path": target_dir.relative_to(root).as_posix(),
        "items": items,
    }


@workspace_v1.get("/file")
def get_workspace_file(
    path: str = Query(..., description="Relative file path within workspace"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    """Safely read file content within workspace boundaries."""
    try:
        target_file = WorkspaceService.validate_path(path)
    except Exception as exc:
        err_msg = str(exc)
        if "access denied" in err_msg.lower() or "forbidden" in err_msg.lower() or "sensitive" in err_msg.lower():
            raise HTTPException(status_code=403, detail=err_msg)
        raise HTTPException(status_code=400, detail=err_msg)


    root = WorkspaceService.get_workspace_root()
    rel_posix = target_file.relative_to(root).as_posix()
    
    if is_sensitive_path(rel_posix):
        raise HTTPException(status_code=403, detail=f"Access to sensitive file '{rel_posix}' is forbidden")

    if not target_file.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    try:
        content = target_file.read_text(encoding="utf-8", errors="replace")
        return {
            "path": rel_posix,
            "name": target_file.name,
            "size": target_file.stat().st_size,
            "content": content,
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to read file: {str(exc)}")


# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# 5b. Workspace Configuration API â€” Active Project Switching
# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

class WorkspaceSetRootRequest(BaseModel):
    path: str = Field(..., min_length=1, description="Absolute path to the project directory on the server")
    name: str = Field(default="", description="Optional display name for the project")


@workspace_v1.post("/set-root")
@workspace_transition
def set_workspace_root(
    req: WorkspaceSetRootRequest,
    user: AuthenticatedUser = Depends(require_role(UserRole.DEVELOPER)),
) -> Dict[str, Any]:
    """
    Switch the active project workspace at runtime.

    Validates the supplied directory path, prevents pointing into the AgentOS
    source tree, updates WORKSPACE_ROOT for the running process, and persists
    the new value to the .env file for across-restart durability.

    Security checks:
    - Path must exist and be a directory
    - Path must not be inside the AgentOS installation directory
    - Path must be an absolute, canonical path
    - No null bytes, no UNC paths, no traversal sequences
    """
    import os
    from pathlib import Path

    raw = req.path.strip()

    # Reject null bytes and UNC paths
    if "\0" in raw:
        raise HTTPException(status_code=400, detail="Null byte detected in path.")
    if raw.startswith("\\\\") or raw.startswith("//"):
        raise HTTPException(status_code=400, detail="UNC network paths are not supported.")
    if ".." in Path(raw).parts:
        raise HTTPException(status_code=400, detail="Path traversal sequences are not allowed.")

    try:
        target = Path(raw).resolve(strict=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid path: {exc}")

    # Must be absolute after resolution
    if not target.is_absolute():
        raise HTTPException(status_code=400, detail="Path must be an absolute directory path.")

    # Must exist and be a directory
    if not target.exists():
        raise HTTPException(status_code=400, detail=f"Directory does not exist: {target}")
    if not target.is_dir():
        raise HTTPException(status_code=400, detail=f"Path is not a directory: {target}")

    # Prevent pointing at the AgentOS installation directory.  The built-in
    # ``workspace`` directory is the one deliberate exception: disconnect
    # already selects it and it is a sandboxed, application-owned workspace.
    from backend.app.config.settings import PROJECT_ROOT
    agentos_root = Path(PROJECT_ROOT).resolve()
    try:
        target.relative_to(agentos_root)
        if target != (agentos_root / "workspace").resolve():
            raise HTTPException(
                status_code=400,
                detail=(
                    "Cannot use the AgentOS installation directory as the workspace root. "
                    "Please choose an external project directory."
                ),
            )
    except ValueError:
        pass  # Good â€” target is outside agentos_root

    # Selecting the current canonical root cannot move the shared workspace.
    # Keep this idempotent operation available while a task is awaiting human
    # approval; the active-work guard remains mandatory for every real change.
    current_root = Path(settings.WORKSPACE_ROOT).resolve()
    is_current_root = target == current_root
    if not is_current_root:
        _require_idle_workspace()

    # Count files for the response (non-recursive, top-level only)
    try:
        items = list(target.iterdir())
        files_count = sum(1 for i in items if i.is_file())
        dirs_count = sum(1 for i in items if i.is_dir())
    except PermissionError:
        raise HTTPException(status_code=403, detail="Permission denied reading directory contents.")

    # Register before changing process state.  A registration failure must not
    # leave the engine pointed at a workspace that the project layer rejected.
    display_name = req.name.strip() or target.name
    from backend.app.services.project_service import ProjectService
    selection_snapshot = ProjectService.workspace_selection_snapshot(user.user_id)
    project = ProjectService.register(str(target), display_name, user.user_id)

    # Persist to .env file for across-restart durability (skipped during pytest)
    persisted = False
    if not is_current_root and "PYTEST_CURRENT_TEST" not in os.environ and getattr(settings, "APP_ENV", "") != "test":
        env_path = agentos_root / ".env"
        try:
            if env_path.exists():
                lines = env_path.read_text(encoding="utf-8").splitlines(keepends=True)
                updated = False
                for i, line in enumerate(lines):
                    if line.startswith("WORKSPACE_ROOT="):
                        lines[i] = f"WORKSPACE_ROOT={target}\n"
                        updated = True
                        break
                if not updated:
                    lines.append(f"WORKSPACE_ROOT={target}\n")
                replacement = "".join(lines)
            else:
                replacement = f"WORKSPACE_ROOT={target}\n"
            temporary = env_path.with_suffix(env_path.suffix + ".workspace-transition")
            temporary.write_text(replacement, encoding="utf-8")
            os.replace(temporary, env_path)
            persisted = True
        except Exception as exc:
            try:
                temporary.unlink(missing_ok=True)
            except Exception:
                pass
            import logging
            logging.getLogger("agentos.workspace").warning(
                "Could not persist WORKSPACE_ROOT to .env: %s", exc
            )
            ProjectService.restore_workspace_selection(
                user.user_id, selection_snapshot, project.get("project_id"),
            )
            raise HTTPException(500, "Could not persist workspace configuration; workspace was not changed.")

    # Commit the process-visible root last, after validation, registration and
    # persistence have all succeeded.  The idempotent case deliberately leaves
    # process state untouched.
    if not is_current_root:
        settings.WORKSPACE_ROOT = str(target)
        os.environ["WORKSPACE_ROOT"] = str(target)

    return {
        "status": "ok",
        "root": display_name,
        "project": project,
        "path": str(target),
        "files_count": files_count,
        "dirs_count": dirs_count,
        "persisted": persisted,
    }


def _require_idle_workspace():
    """Compatibility wrapper retained for existing route/tests imports."""
    require_idle_workspace()


@workspace_v1.post("/disconnect")
@workspace_transition
def disconnect_workspace_v1(
    user: AuthenticatedUser = Depends(require_role(UserRole.DEVELOPER)),
) -> Dict[str, Any]:
    """
    Safely disconnect the active workspace.
    Resets WORKSPACE_ROOT to the default sandboxed empty workspace directory
    and cleans up .env configuration.
    """
    import os
    from pathlib import Path
    from backend.app.config.settings import PROJECT_ROOT

    _require_idle_workspace()
    agentos_root = Path(PROJECT_ROOT).resolve()
    default_workspace = (agentos_root / "workspace").resolve()
    default_workspace.mkdir(parents=True, exist_ok=True)

    from backend.app.services.project_service import ProjectService
    ProjectService.deselect(user.user_id)
    settings.WORKSPACE_ROOT = str(default_workspace)
    os.environ["WORKSPACE_ROOT"] = str(default_workspace)

    # Clean up .env persistence
    if "PYTEST_CURRENT_TEST" not in os.environ and getattr(settings, "APP_ENV", "") != "test":
        env_path = agentos_root / ".env"
        try:
            if env_path.exists():
                lines = env_path.read_text(encoding="utf-8").splitlines(keepends=True)
                lines = [l for l in lines if not l.startswith("WORKSPACE_ROOT=")]
                env_path.write_text("".join(lines), encoding="utf-8")
        except Exception:
            pass

    return {
        "status": "ok",
        "message": "Workspace disconnected successfully.",
        "root": "workspace",
        "path": str(default_workspace),
        "disconnected": True,
    }


@workspace_v1.get("/info")
def get_workspace_info(
    user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    """
    Return metadata about the currently active workspace.
    Does not expose sensitive configuration or secrets.
    """
    from pathlib import Path
    root = WorkspaceService.get_workspace_root()

    # Count top-level items
    try:
        items = list(root.iterdir())
        files_count = sum(1 for i in items if i.is_file())
        dirs_count = sum(1 for i in items if i.is_dir())
        is_empty = len(items) == 0 or (len(items) == 1 and items[0].name == ".gitkeep")
    except Exception:
        files_count = 0
        dirs_count = 0
        is_empty = True

    # Detect git branch safely
    git_branch = None
    try:
        import subprocess
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
            cwd=str(root),
        )
        if result.returncode == 0:
            git_branch = result.stdout.strip() or None
    except Exception:
        pass

    return {
        "root": root.name,
        "is_empty": is_empty,
        "files_count": files_count,
        "dirs_count": dirs_count,
        "git_branch": git_branch,
    }


class CreateProjectRequestV1(BaseModel):
    name: str = Field(..., min_length=1, description="Project name")
    location: str = Field(default="", description="Parent directory where the project will be created; defaults to DEFAULT_PROJECTS_DIR when omitted")
    instruction: Optional[str] = Field(default="", description="Natural-language project instruction")
    auto_start_task: bool = Field(default=True, description="Whether to automatically start an engineering task")


@workspace_v1.post("/create-project")
@workspace_transition
def create_project_v1(
    req: CreateProjectRequestV1,
    user: AuthenticatedUser = Depends(require_role(UserRole.DEVELOPER)),
) -> Dict[str, Any]:
    """
    Create a new software project from scratch and establish it as the active workspace.
    Optionally launches the Supervisor multi-agent engineering workflow to implement the instruction.
    """
    _require_idle_workspace()
    from pathlib import Path
    from backend.app.services.project_creator import (
        ProjectCreatorService,
        ProjectCreationError,
        ProjectConflictError,
    )

    location = req.location.strip()
    if not location:
        default_dir = Path(settings.DEFAULT_PROJECTS_DIR).expanduser().resolve()
        default_dir.mkdir(parents=True, exist_ok=True)
        location = str(default_dir)

    try:
        project_meta = ProjectCreatorService.create_project(
            name=req.name,
            location=location,
            instruction=req.instruction,
        )
    except ProjectConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except ProjectCreationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to create project: {str(exc)}")

    # Creation deliberately does not mutate WORKSPACE_ROOT.  Reuse the same
    # validated transition used by an existing-project connection.
    connected = set_workspace_root(
        WorkspaceSetRootRequest(path=project_meta['path'], name=req.name), user,
    )
    project = connected['project']
    task_id = None
    if req.instruction and req.instruction.strip() and req.auto_start_task:
        from backend.app.models.task import TaskRequest
        from backend.app.services.task_service import TaskService
        from backend.app.services.multi_agent_service import MultiAgentService
        import threading

        task_req = TaskRequest(instruction=req.instruction.strip())
        task_record = TaskService.create_task(request=task_req)
        task_id = task_record.task_id
        from backend.app.services.project_service import ProjectService
        ProjectService.attach_task(task_id, project['project_id'], None, user.user_id, req.instruction.strip())
        from backend.app.services.local_model_settings import model_preference
        from backend.app.db.database import get_db_session
        from backend.app.db.models import TaskModel
        with get_db_session() as db:
            record = db.get(TaskModel, task_id)
            record.task_metadata = {**record.task_metadata, 'model_selection': model_preference(user.user_id), 'model_owner': user.user_id}

        # The surrounding route owns workspace_transition_lock.  Reserve the
        # shared root before launching the auto-start worker.
        admit_workspace_task(task_id)

        EventService.record_event(
            task_id=task_id,
            event_type="PROJECT_CREATED",
            payload={
                "project_name": req.name,
                "project_path": project_meta["path"],
                "instruction": req.instruction.strip(),
            },
        )

        def _bg_execute():
            try:
                TaskService.update_task_status(task_record.task_id, TaskStatus.PLANNING)
                MultiAgentService.start_task(instruction=req.instruction.strip(), sync=True, task_id=task_id)
            except Exception as exc:
                try:
                    TaskService.set_error(task_record.task_id, str(exc))
                finally:
                    release_workspace_task(task_id)

        try:
            threading.Thread(target=_bg_execute, daemon=True, name=f"proj-exec-{task_id[:8]}").start()
        except Exception as exc:
            try:
                TaskService.set_error(task_id, str(exc))
            finally:
                release_workspace_task(task_id)
            raise HTTPException(500, "Could not start project task worker.") from exc

    return {
        "status": "ok",
        "project_name": project_meta["project_name"],
        "path": project_meta["path"],
        "git_initialized": project_meta.get("git_initialized", False),
        "venv_created": project_meta.get("venv_created", False),
        "venv_path": project_meta.get("venv_path"),
        "task_id": task_id,
    }


# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# 6. Evaluations & Intelligence APIs
# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€




# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# 7. Streaming & WebSocket Events
# â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€




# Register all sub-routers to v1
v1_router.include_router(auth_v1)
v1_router.include_router(tasks_v1)
v1_router.include_router(agents_v1)
v1_router.include_router(approvals_v1)
v1_router.include_router(workspace_v1)
v1_router.include_router(intelligence_v1)
v1_router.include_router(evaluations_v1)
v1_router.include_router(system_v1)
v1_router.include_router(events_v1)
v1_router.include_router(artifacts_v1)

from backend.app.voice.router import router as voice_v1
v1_router.include_router(voice_v1)



from backend.app.api.routes.projects import router as projects_router
v1_router.include_router(projects_router)
