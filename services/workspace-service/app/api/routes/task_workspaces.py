"""Task-oriented workspace API consumed by the Developer Workspace UI (/api/v1/workspaces).

``task_id`` is the CodeBridge project UUID. Every endpoint is a thin adapter over the real
workspace lifecycle in :class:`WorkspaceService`: files are read from and written to the
workspace's extracted repository snapshot, never from demo data.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.github_client import GitHubServiceClient
from app.clients.project_client import ProjectClient, assert_workspace_access
from app.core.config import Settings
from app.core.database import get_db_session
from app.core.dependencies import (
    AuthContext,
    get_docker_adapter,
    get_github_service_client,
    get_metrics_registry,
    get_project_client,
    get_settings,
    require_any_authenticated,
    require_owner_or_freelancer,
)
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationError
from app.core.logging import MetricsRegistry
from app.core.security import UserRole, get_request_id
from app.models.workspace import Workspace, WorkspaceStatus
from app.repositories.workspace_repository import WorkspaceRepository
from app.schemas.workspace import WorkspaceProvisionRequest, WorkspaceRefreshRequest
from app.services.docker_adapter import DockerRuntimeAdapter
from app.services.workspace_service import WorkspaceService

router = APIRouter(prefix="/workspaces", tags=["Workspaces Frontend"])

_MAX_TREE_ENTRIES = 2000
_MAX_READ_BYTES = 512 * 1024
_MAX_WRITE_BYTES = 512 * 1024
_SKIPPED_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"})
_EDITABLE_STATUSES = frozenset({WorkspaceStatus.READY, WorkspaceStatus.RUNNING})
_LANGUAGES = {
    ".py": "python",
    ".md": "markdown",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".json": "json",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".toml": "toml",
    ".html": "html",
    ".css": "css",
    ".sql": "sql",
    ".sh": "shell",
    ".go": "go",
    ".java": "java",
    ".rs": "rust",
}
# UI vocabulary: idle (no workspace) / provisioning / running / stopped.
_UI_STATUS = {
    WorkspaceStatus.PROVISIONING: "provisioning",
    WorkspaceStatus.READY: "stopped",
    WorkspaceStatus.RUNNING: "running",
    WorkspaceStatus.STOPPED: "stopped",
}


class FileSaveRequest(BaseModel):
    path: str = Field(min_length=1, max_length=500)
    content: str = Field(default="")


class _Ctx:
    def __init__(
        self,
        *,
        session: AsyncSession,
        settings: Settings,
        project_client: ProjectClient,
        github_client: GitHubServiceClient,
        docker_adapter: DockerRuntimeAdapter,
        metrics: MetricsRegistry,
    ) -> None:
        self.session = session
        self.settings = settings
        self.project_client = project_client
        self.service = WorkspaceService(
            session=session,
            settings=settings,
            project_client=project_client,
            github_client=github_client,
            docker_adapter=docker_adapter,
            metrics=metrics,
        )
        self.repo = WorkspaceRepository(session)


def _ctx(
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    project_client: ProjectClient = Depends(get_project_client),
    github_client: GitHubServiceClient = Depends(get_github_service_client),
    docker_adapter: DockerRuntimeAdapter = Depends(get_docker_adapter),
    metrics: MetricsRegistry = Depends(get_metrics_registry),
) -> _Ctx:
    return _Ctx(
        session=session,
        settings=settings,
        project_client=project_client,
        github_client=github_client,
        docker_adapter=docker_adapter,
        metrics=metrics,
    )


def _parse_task_id(task_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(task_id)
    except ValueError as exc:
        raise ValidationError("task_id must be a valid project UUID.", error_code="INVALID_TASK_ID") from exc


async def _authorize(
    ctx: _Ctx, *, project_id: uuid.UUID, auth_ctx: AuthContext, request: Request, allow_admin_read: bool
) -> None:
    project = await ctx.project_client.get_project(
        project_id,
        bearer_token=auth_ctx.bearer_token,
        request_id=get_request_id(request),
    )
    assert_workspace_access(project, auth_ctx.user, allow_admin_read=allow_admin_read)


def _workspace_root(ws: Workspace) -> Path:
    return Path(ws.workspace_path).resolve()


def _resolve_file(ws: Workspace, raw_path: str) -> Path:
    cleaned = raw_path.strip().replace("\\", "/").lstrip("/")
    parts = [part for part in cleaned.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts) or any(part in _SKIPPED_DIRS for part in parts):
        raise ValidationError("Invalid file path.", error_code="INVALID_FILE_PATH")
    root = _workspace_root(ws)
    target = (root / "/".join(parts)).resolve()
    if not target.is_relative_to(root) or target == root:
        raise ValidationError("Invalid file path.", error_code="INVALID_FILE_PATH")
    return target


def _language(path: str) -> str:
    return _LANGUAGES.get(Path(path).suffix.lower(), "plaintext")


def _serialize(ws: Workspace | None) -> dict[str, Any]:
    if ws is None:
        return {
            "status": "idle",
            "workspaceId": None,
            "image": None,
            "template": None,
            "cpu": None,
            "memory": None,
            "expiresAt": None,
            "repoAccess": "read-only snapshot",
            "commit": None,
            "repository": None,
            "lastError": None,
        }
    expires = ws.expires_at
    return {
        "status": _UI_STATUS.get(ws.status, "idle"),
        "rawStatus": ws.status.value,
        "workspaceId": str(ws.id),
        "image": ws.runtime_image,
        "template": ws.runtime_image,
        "cpu": f"{ws.cpu_limit} vCPU",
        "memory": f"{ws.memory_limit_mb} MB",
        "expiresAt": (expires if expires.tzinfo else expires.replace(tzinfo=UTC)).isoformat(),
        "repoAccess": "read-only snapshot",
        "commit": ws.repository_ref,
        "repository": ws.repository_full_name,
        "fileCount": ws.file_count,
        "lastError": ws.last_error,
    }


async def _active_workspace(ctx: _Ctx, project_id: uuid.UUID) -> Workspace | None:
    return await ctx.repo.get_active_by_project_id(project_id)


async def _ensure_snapshot_on_disk(
    ctx: _Ctx, ws: Workspace, *, auth_ctx: AuthContext, request: Request
) -> Workspace:
    """Re-extract the repository snapshot if host storage was wiped (e.g. after a redeploy)."""
    if _workspace_root(ws).is_dir() or ws.status == WorkspaceStatus.PROVISIONING:
        return ws
    if auth_ctx.user.role == UserRole.ADMIN:
        return ws
    await ctx.service.refresh_workspace(
        workspace_id=ws.id,
        payload=WorkspaceRefreshRequest(ref=ws.repository_ref),
        auth_ctx=auth_ctx,
        request_id=get_request_id(request),
    )
    refreshed = await _active_workspace(ctx, ws.project_id)
    return refreshed or ws


@router.get("/{task_id}", summary="Get the workspace state for a task (project)")
async def get_task_workspace(
    task_id: str,
    request: Request,
    auth_ctx: AuthContext = Depends(require_any_authenticated),
    ctx: _Ctx = Depends(_ctx),
) -> dict[str, Any]:
    project_id = _parse_task_id(task_id)
    await _authorize(ctx, project_id=project_id, auth_ctx=auth_ctx, request=request, allow_admin_read=True)
    return _serialize(await _active_workspace(ctx, project_id))


@router.post("/{task_id}/start", summary="Provision (first time) or start the task workspace")
async def start_task_workspace(
    task_id: str,
    request: Request,
    auth_ctx: AuthContext = Depends(require_owner_or_freelancer),
    ctx: _Ctx = Depends(_ctx),
) -> dict[str, Any]:
    project_id = _parse_task_id(task_id)
    request_id = get_request_id(request)
    ws = await _active_workspace(ctx, project_id)
    if ws is None:
        await ctx.service.provision_workspace(
            project_id=project_id,
            payload=WorkspaceProvisionRequest(auto_start=True),
            auth_ctx=auth_ctx,
            request_id=request_id,
        )
    elif ws.status in {WorkspaceStatus.READY, WorkspaceStatus.STOPPED}:
        await ctx.service.start_workspace(workspace_id=ws.id, auth_ctx=auth_ctx, request_id=request_id)
    else:
        await _authorize(ctx, project_id=project_id, auth_ctx=auth_ctx, request=request, allow_admin_read=False)
    current = await _active_workspace(ctx, project_id)
    if current is not None:
        current = await _ensure_snapshot_on_disk(ctx, current, auth_ctx=auth_ctx, request=request)
    return _serialize(current)


@router.post("/{task_id}/stop", summary="Stop the task workspace")
async def stop_task_workspace(
    task_id: str,
    request: Request,
    auth_ctx: AuthContext = Depends(require_owner_or_freelancer),
    ctx: _Ctx = Depends(_ctx),
) -> dict[str, Any]:
    project_id = _parse_task_id(task_id)
    ws = await _active_workspace(ctx, project_id)
    if ws is None:
        await _authorize(ctx, project_id=project_id, auth_ctx=auth_ctx, request=request, allow_admin_read=False)
        return _serialize(None)
    if ws.status in {WorkspaceStatus.READY, WorkspaceStatus.RUNNING}:
        await ctx.service.stop_workspace(
            workspace_id=ws.id, auth_ctx=auth_ctx, request_id=get_request_id(request)
        )
    else:
        await _authorize(ctx, project_id=project_id, auth_ctx=auth_ctx, request=request, allow_admin_read=False)
    return _serialize(await _active_workspace(ctx, project_id))


@router.post("/{task_id}/reset", summary="Discard local changes and restore the repository snapshot")
async def reset_task_workspace(
    task_id: str,
    request: Request,
    auth_ctx: AuthContext = Depends(require_owner_or_freelancer),
    ctx: _Ctx = Depends(_ctx),
) -> dict[str, Any]:
    project_id = _parse_task_id(task_id)
    ws = await _active_workspace(ctx, project_id)
    if ws is None:
        await _authorize(ctx, project_id=project_id, auth_ctx=auth_ctx, request=request, allow_admin_read=False)
        raise ConflictError("Start the workspace before resetting it.", error_code="WORKSPACE_NOT_STARTED")
    await ctx.service.refresh_workspace(
        workspace_id=ws.id,
        payload=WorkspaceRefreshRequest(ref=ws.repository_ref),
        auth_ctx=auth_ctx,
        request_id=get_request_id(request),
    )
    return _serialize(await _active_workspace(ctx, project_id))


async def _readable_workspace(
    ctx: _Ctx, task_id: str, *, auth_ctx: AuthContext, request: Request
) -> Workspace:
    project_id = _parse_task_id(task_id)
    await _authorize(ctx, project_id=project_id, auth_ctx=auth_ctx, request=request, allow_admin_read=True)
    ws = await _active_workspace(ctx, project_id)
    if ws is None:
        raise NotFoundError("Start the workspace to browse repository files.", error_code="WORKSPACE_NOT_STARTED")
    return await _ensure_snapshot_on_disk(ctx, ws, auth_ctx=auth_ctx, request=request)


@router.get("/{task_id}/files", summary="List files in the task workspace")
async def get_task_files(
    task_id: str,
    request: Request,
    auth_ctx: AuthContext = Depends(require_any_authenticated),
    ctx: _Ctx = Depends(_ctx),
) -> dict[str, Any]:
    ws = await _readable_workspace(ctx, task_id, auth_ctx=auth_ctx, request=request)
    root = _workspace_root(ws)
    items: list[dict[str, Any]] = []
    truncated = False
    if root.is_dir():
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root)
            if any(part in _SKIPPED_DIRS for part in rel.parts) or path.is_symlink():
                continue
            if len(items) >= _MAX_TREE_ENTRIES:
                truncated = True
                break
            if path.is_dir():
                items.append({"path": rel.as_posix(), "type": "dir", "size": 0})
            elif path.is_file():
                items.append({"path": rel.as_posix(), "type": "file", "size": path.stat().st_size})
    return {"commit": ws.repository_ref, "items": items, "files": items, "truncated": truncated}


@router.get("/{task_id}/files/content", summary="Read a file from the task workspace")
async def get_task_file_content(
    task_id: str,
    request: Request,
    path: str = Query(..., min_length=1, max_length=500, description="File path within the workspace"),
    auth_ctx: AuthContext = Depends(require_any_authenticated),
    ctx: _Ctx = Depends(_ctx),
) -> dict[str, Any]:
    ws = await _readable_workspace(ctx, task_id, auth_ctx=auth_ctx, request=request)
    target = _resolve_file(ws, path)
    if not target.is_file() or target.is_symlink():
        raise NotFoundError("File not found in workspace.", error_code="FILE_NOT_FOUND")
    rel = target.relative_to(_workspace_root(ws)).as_posix()
    size = target.stat().st_size
    if size > _MAX_READ_BYTES:
        return {"path": rel, "language": _language(rel), "content": "", "truncated": True, "isBinary": False, "size": size}
    raw = target.read_bytes()
    if b"\x00" in raw[:8192]:
        return {"path": rel, "language": "plaintext", "content": "", "truncated": False, "isBinary": True, "size": size}
    return {
        "path": rel,
        "language": _language(rel),
        "content": raw.decode("utf-8", errors="replace"),
        "truncated": False,
        "isBinary": False,
        "size": size,
    }


@router.put("/{task_id}/files/content", summary="Save a file in the task workspace")
@router.post("/{task_id}/files/content", summary="Save a file in the task workspace (POST alias)", include_in_schema=False)
async def save_task_file_content(
    task_id: str,
    payload: FileSaveRequest,
    request: Request,
    auth_ctx: AuthContext = Depends(require_owner_or_freelancer),
    ctx: _Ctx = Depends(_ctx),
) -> dict[str, Any]:
    if auth_ctx.user.role != UserRole.FREELANCER:
        raise ForbiddenError("Only the assigned freelancer may edit workspace files.")
    project_id = _parse_task_id(task_id)
    await _authorize(ctx, project_id=project_id, auth_ctx=auth_ctx, request=request, allow_admin_read=False)
    ws = await _active_workspace(ctx, project_id)
    if ws is None or ws.status not in _EDITABLE_STATUSES:
        raise ConflictError("Start the workspace before editing files.", error_code="WORKSPACE_NOT_RUNNING")
    ws = await _ensure_snapshot_on_disk(ctx, ws, auth_ctx=auth_ctx, request=request)
    encoded = payload.content.encode("utf-8")
    if len(encoded) > _MAX_WRITE_BYTES:
        raise ValidationError("File content exceeds the 512 KB limit.", error_code="FILE_TOO_LARGE")
    target = _resolve_file(ws, payload.path)
    if target.is_symlink() or target.is_dir():
        raise ValidationError("Invalid file path.", error_code="INVALID_FILE_PATH")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(encoded)
    saved_at = datetime.now(UTC)
    ws.updated_at = saved_at
    await ctx.session.commit()
    return {"path": target.relative_to(_workspace_root(ws)).as_posix(), "savedAt": saved_at.isoformat()}
