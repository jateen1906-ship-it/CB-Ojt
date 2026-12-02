"""Tasks routes under /api/v1/tasks matching the freelancer workspace and dashboard contracts.

A "task" is the freelancer-facing view of a project. Every response is scoped to the caller:
freelancers only see projects they are (or were) assigned to, owners only see their own
projects, and admins see recent platform projects.
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import Settings
from app.core.database import get_db_session
from app.core.dependencies import get_settings, require_any_authenticated
from app.core.exceptions import ProjectNotFoundError
from app.core.security import AuthenticatedUser, UserRole
from app.models.assignment import Assignment, AssignmentStatus
from app.models.project import Project, ProjectStatus
from app.services.project_service import ProjectService

router = APIRouter(prefix="/tasks", tags=["Tasks"])

_TASK_LIST_LIMIT = 50

_STATUS_TO_TASK_STATUS = {
    ProjectStatus.OPEN: "in_progress",
    ProjectStatus.ASSIGNED: "in_progress",
    ProjectStatus.IN_PROGRESS: "in_progress",
    ProjectStatus.CHANGES_REQUESTED: "in_progress",
    ProjectStatus.COMPLETED: "completed",
    ProjectStatus.CANCELLED: "completed",
}


def _due_iso(proj: Project) -> str:
    return datetime.combine(proj.deadline, datetime.min.time(), tzinfo=UTC).isoformat()


def _to_task_summary(proj: Project) -> dict[str, Any]:
    return {
        "id": str(proj.id),
        "title": proj.title,
        "projectTitle": proj.title,
        "status": _STATUS_TO_TASK_STATUS.get(proj.status, "in_progress"),
        "projectStatus": proj.status.value,
        "reward": float(proj.budget),
        "currency": proj.currency,
        "dueAt": _due_iso(proj),
    }


@router.get("/mine", summary="List tasks visible to the caller")
@router.get("/mine/", summary="List tasks visible to the caller (slash)", include_in_schema=False)
async def get_my_tasks(
    current_user: AuthenticatedUser = Depends(require_any_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    stmt = select(Project).order_by(Project.created_at.desc()).limit(_TASK_LIST_LIMIT)
    if current_user.role == UserRole.FREELANCER:
        stmt = stmt.where(
            Project.id.in_(
                select(Assignment.project_id).where(
                    Assignment.freelancer_id == current_user.id,
                    Assignment.status.in_([AssignmentStatus.ACTIVE, AssignmentStatus.COMPLETED]),
                )
            )
        )
    elif current_user.role == UserRole.OWNER:
        stmt = stmt.where(Project.owner_id == current_user.id)

    projects = (await session.execute(stmt)).scalars().all()
    return {"items": [_to_task_summary(p) for p in projects]}


@router.get("/{task_id}", summary="Get detailed task specification")
async def get_task_detail(
    task_id: str,
    request: Request,
    current_user: AuthenticatedUser = Depends(require_any_authenticated),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    try:
        project_id = uuid.UUID(task_id)
    except ValueError as exc:
        raise ProjectNotFoundError() from exc

    # Reuses the canonical read-access rules (owner / assigned freelancer / OPEN / admin).
    service = ProjectService(
        session,
        settings,
        identity_client=getattr(request.app.state, "identity_client", None),
    )
    project_view = await service.get_project(project_id=project_id, viewer=current_user)

    stmt = (
        select(Project)
        .options(selectinload(Project.assignments))
        .where(Project.id == project_id)
    )
    proj = (await session.execute(stmt)).scalar_one_or_none()
    if proj is None:
        raise ProjectNotFoundError()

    expected_result = project_view.expected_result
    criteria_lines = [
        line.strip(" -*\t")
        for line in (expected_result or "").splitlines()
        if line.strip(" -*\t")
    ] or [expected_result]
    criteria = [
        {"id": f"C{index}", "text": text, "testIds": [], "required": True}
        for index, text in enumerate(criteria_lines, start=1)
    ]

    history: list[dict[str, Any]] = [
        {"at": proj.created_at.isoformat(), "type": "created", "text": "Project created by owner"}
    ]
    if proj.published_at:
        history.append(
            {"at": proj.published_at.isoformat(), "type": "published", "text": "Project published"}
        )
    for assignment in sorted(proj.assignments or [], key=lambda a: a.assigned_at):
        history.append(
            {
                "at": assignment.assigned_at.isoformat(),
                "type": "assigned",
                "text": f"Freelancer assignment {assignment.status.value.lower()}",
            }
        )
    if proj.closed_at:
        history.append(
            {
                "at": proj.closed_at.isoformat(),
                "type": proj.status.value.lower(),
                "text": f"Project {proj.status.value.lower().replace('_', ' ')}",
            }
        )

    return {
        **_to_task_summary(proj),
        "ownerId": str(proj.owner_id),
        "ownerName": "Project owner",
        "freelancerName": project_view.freelancerName,
        "stack": list(project_view.required_skills),
        # The connected repository (if any) is served by GitHub Service at
        # /projects/{id}/github/status; these fields are placeholders until it is connected.
        "repo": {"name": "", "branch": "", "commit": ""},
        "brief": [proj.description, f"Expected result: {expected_result}"],
        "criteria": criteria,
        "history": history,
    }
