"""Freelancer applications and owner hire/accept/reject decisions."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.identity_client import IdentityClient
from app.clients.notification_client import notify
from app.core.config import Settings
from app.core.exceptions import (
    ConcurrentAssignmentConflictError,
    ForbiddenError,
    InvalidFreelancerError,
    InvalidProjectStatusError,
    ProjectNotFoundError,
    ValidationError,
)
from app.core.logging import get_logger
from app.core.security import AuthenticatedUser
from app.models.application import ApplicationStatus, ProjectApplication
from app.models.base import utc_now
from app.models.project import Project, ProjectStatus
from app.repositories.assignment_repository import AssignmentRepository
from app.schemas.application import ApplicationListResponse, ApplicationResponse

logger = get_logger("services.application")


def _to_response(app: ProjectApplication, title: str | None = None) -> ApplicationResponse:
    resp = ApplicationResponse.model_validate(app)
    resp.project_title = title
    return resp


class ApplicationService:
    def __init__(self, session: AsyncSession, settings: Settings, identity_client: IdentityClient) -> None:
        self.session = session
        self.settings = settings
        self.identity_client = identity_client
        self.assignments = AssignmentRepository(session)

    async def _notify(
        self, user_id: uuid.UUID, event: str, title: str, message: str, project_id: uuid.UUID, key: str
    ) -> None:
        await notify(
            base_url=self.settings.NOTIFICATION_SERVICE_URL,
            service_key=self.settings.INTERNAL_SERVICE_KEY,
            user_id=user_id,
            event_type=event,
            title=title,
            message=message,
            project_id=project_id,
            idempotency_key=key,
        )

    async def _project(self, project_id: uuid.UUID, *, for_update: bool = False) -> Project:
        stmt = select(Project).where(Project.id == project_id)
        if for_update:
            bind = self.session.get_bind()
            if bind is not None and bind.dialect.name != "sqlite":
                stmt = stmt.with_for_update()
        project = (await self.session.execute(stmt)).scalar_one_or_none()
        if project is None:
            raise ProjectNotFoundError()
        return project

    async def _own_application(self, project_id: uuid.UUID, freelancer_id: uuid.UUID) -> ProjectApplication | None:
        return (
            await self.session.execute(
                select(ProjectApplication).where(
                    ProjectApplication.project_id == project_id,
                    ProjectApplication.freelancer_id == freelancer_id,
                )
            )
        ).scalar_one_or_none()

    async def apply(
        self, *, project_id: uuid.UUID, freelancer: AuthenticatedUser, message: str | None
    ) -> ApplicationResponse:
        project = await self._project(project_id)
        if project.owner_id == freelancer.id:
            raise InvalidFreelancerError("You cannot apply to your own project.")
        if project.status != ProjectStatus.OPEN:
            raise InvalidProjectStatusError("This project is no longer accepting applications.")

        existing = await self._own_application(project_id, freelancer.id)
        if existing is not None:
            if existing.status in {ApplicationStatus.PENDING, ApplicationStatus.ACCEPTED}:
                return _to_response(existing, project.title)
            if existing.status == ApplicationStatus.REJECTED:
                raise ValidationError("The owner has already declined your application.", status_code=409)
            existing.status = ApplicationStatus.PENDING
            existing.message = message
            existing.updated_at = utc_now()
            app = existing
        else:
            app = ProjectApplication(project_id=project_id, freelancer_id=freelancer.id, message=message)
            self.session.add(app)
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ValidationError("You have already applied to this project.", status_code=409) from exc
        await self.session.refresh(app)

        await self._notify(
            project.owner_id,
            "project.application_received",
            "New application",
            f'A freelancer applied to "{project.title}". Open the project to review their profile.',
            project.id,
            f"application-received:{app.id}",
        )
        return _to_response(app, project.title)

    async def withdraw(self, *, project_id: uuid.UUID, freelancer: AuthenticatedUser) -> ApplicationResponse:
        app = await self._own_application(project_id, freelancer.id)
        if app is None:
            raise ProjectNotFoundError("Application not found.")
        if app.status == ApplicationStatus.PENDING:
            app.status = ApplicationStatus.WITHDRAWN
            app.updated_at = utc_now()
            await self.session.commit()
            await self.session.refresh(app)
        return _to_response(app)

    async def list_for_project(self, *, project_id: uuid.UUID, owner: AuthenticatedUser) -> ApplicationListResponse:
        project = await self._project(project_id)
        if project.owner_id != owner.id:
            raise ForbiddenError("Only the project owner may view applications.")
        rows = (
            await self.session.execute(
                select(ProjectApplication)
                .where(
                    ProjectApplication.project_id == project_id,
                    ProjectApplication.status != ApplicationStatus.WITHDRAWN,
                )
                .order_by(ProjectApplication.created_at.desc())
            )
        ).scalars().all()
        items = [_to_response(a, project.title) for a in rows]
        return ApplicationListResponse(items=items, total=len(items))

    async def list_mine(self, *, freelancer: AuthenticatedUser) -> ApplicationListResponse:
        rows = (
            await self.session.execute(
                select(ProjectApplication, Project.title)
                .join(Project, Project.id == ProjectApplication.project_id)
                .where(ProjectApplication.freelancer_id == freelancer.id)
                .order_by(ProjectApplication.created_at.desc())
            )
        ).all()
        items = [_to_response(a, title) for a, title in rows]
        return ApplicationListResponse(items=items, total=len(items))

    async def reject(
        self, *, project_id: uuid.UUID, application_id: uuid.UUID, owner: AuthenticatedUser
    ) -> ApplicationResponse:
        project = await self._project(project_id)
        if project.owner_id != owner.id:
            raise ForbiddenError("Only the project owner may decide on applications.")
        app = await self.session.get(ProjectApplication, application_id)
        if app is None or app.project_id != project_id:
            raise ProjectNotFoundError("Application not found.")
        if app.status != ApplicationStatus.PENDING:
            raise ValidationError("Only pending applications can be declined.", status_code=409)
        app.status = ApplicationStatus.REJECTED
        app.updated_at = utc_now()
        await self.session.commit()
        await self.session.refresh(app)
        await self._notify(
            app.freelancer_id,
            "project.application_rejected",
            "Application declined",
            f'The owner of "{project.title}" chose not to move forward.',
            project.id,
            f"application-rejected:{app.id}",
        )
        return _to_response(app, project.title)

    async def accept(
        self, *, project_id: uuid.UUID, application_id: uuid.UUID, owner: AuthenticatedUser
    ) -> ApplicationResponse:
        app = await self.session.get(ProjectApplication, application_id)
        if app is None or app.project_id != project_id:
            raise ProjectNotFoundError("Application not found.")
        if app.status != ApplicationStatus.PENDING:
            raise ValidationError("Only pending applications can be accepted.", status_code=409)
        return await self._hire(project_id=project_id, freelancer_id=app.freelancer_id, owner=owner)

    async def hire(
        self, *, project_id: uuid.UUID, freelancer_id: uuid.UUID, owner: AuthenticatedUser, request_id: str
    ) -> ApplicationResponse:
        if freelancer_id == owner.id:
            raise InvalidFreelancerError("You cannot hire yourself.")
        await self.identity_client.verify_freelancer(freelancer_id, request_id=request_id)
        return await self._hire(project_id=project_id, freelancer_id=freelancer_id, owner=owner)

    async def _hire(
        self, *, project_id: uuid.UUID, freelancer_id: uuid.UUID, owner: AuthenticatedUser
    ) -> ApplicationResponse:
        project = await self._project(project_id, for_update=True)
        if project.owner_id != owner.id:
            raise ForbiddenError("Only the project owner may hire for this project.")
        if project.status != ProjectStatus.OPEN:
            raise InvalidProjectStatusError("Only OPEN projects can be assigned.")
        if await self.assignments.get_active_by_project_id(project_id, for_update=True) is not None:
            raise ConcurrentAssignmentConflictError("Project already has a freelancer.")

        now = utc_now()
        apps = list(
            (
                await self.session.execute(
                    select(ProjectApplication).where(ProjectApplication.project_id == project_id)
                )
            ).scalars().all()
        )
        chosen = next((a for a in apps if a.freelancer_id == freelancer_id), None)
        if chosen is None:
            chosen = ProjectApplication(
                project_id=project_id, freelancer_id=freelancer_id, message=None, created_at=now
            )
            self.session.add(chosen)
        chosen.status = ApplicationStatus.ACCEPTED
        chosen.updated_at = now
        rejected = [a for a in apps if a is not chosen and a.status == ApplicationStatus.PENDING]
        for a in rejected:
            a.status = ApplicationStatus.REJECTED
            a.updated_at = now

        try:
            await self.assignments.create_assignment(
                project_id=project_id, freelancer_id=freelancer_id, assigned_by=owner.id, assigned_at=now
            )
            project.status = ProjectStatus.IN_PROGRESS
            project.updated_at = now
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConcurrentAssignmentConflictError() from exc
        await self.session.refresh(chosen)
        title = project.title

        logger.info(
            "Freelancer hired",
            extra={"event": "freelancer_hired", "project_id": str(project_id), "freelancer_id": str(freelancer_id)},
        )
        await self._notify(
            freelancer_id,
            "project.freelancer_hired",
            "You're hired!",
            f'You were hired for "{title}". It is now in your workspace.',
            project_id,
            f"hired:{project_id}:{freelancer_id}",
        )
        for a in rejected:
            await self._notify(
                a.freelancer_id,
                "project.application_rejected",
                "Application declined",
                f'The owner of "{title}" chose another freelancer.',
                project_id,
                f"application-rejected:{a.id}",
            )
        return _to_response(chosen, title)
