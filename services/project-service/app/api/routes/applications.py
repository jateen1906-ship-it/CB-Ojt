"""Freelancer applications and owner hiring routes."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.identity_client import IdentityClient
from app.core.config import Settings
from app.core.database import get_db_session
from app.core.dependencies import get_identity_client, get_settings, require_freelancer, require_owner
from app.core.security import AuthenticatedUser, get_request_id
from app.schemas.application import ApplicationListResponse, ApplicationResponse, ApplyRequest, HireRequest
from app.services.application_service import ApplicationService

router = APIRouter(tags=["Applications"])


async def _invalidate(request: Request, project_id: uuid.UUID) -> None:
    redis_mgr = getattr(request.app.state, "redis_manager", None)
    if redis_mgr and redis_mgr.is_available:
        await redis_mgr.delete_pattern("codebridge:projects:list:*")
        await redis_mgr.delete_pattern(f"codebridge:project:{project_id}")


def _svc(
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    identity: IdentityClient = Depends(get_identity_client),
) -> ApplicationService:
    return ApplicationService(session, settings, identity)


@router.get("/applications/mine", response_model=ApplicationListResponse, summary="List my applications (FREELANCER)")
async def list_my_applications(
    user: AuthenticatedUser = Depends(require_freelancer),
    svc: ApplicationService = Depends(_svc),
) -> ApplicationListResponse:
    return await svc.list_mine(freelancer=user)


@router.post(
    "/projects/{project_id}/applications",
    response_model=ApplicationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Apply to an OPEN project (FREELANCER)",
)
async def apply_to_project(
    project_id: uuid.UUID,
    payload: ApplyRequest,
    user: AuthenticatedUser = Depends(require_freelancer),
    svc: ApplicationService = Depends(_svc),
) -> ApplicationResponse:
    return await svc.apply(project_id=project_id, freelancer=user, message=payload.message)


@router.delete(
    "/projects/{project_id}/applications/mine",
    response_model=ApplicationResponse,
    summary="Withdraw my pending application (FREELANCER)",
)
async def withdraw_application(
    project_id: uuid.UUID,
    user: AuthenticatedUser = Depends(require_freelancer),
    svc: ApplicationService = Depends(_svc),
) -> ApplicationResponse:
    return await svc.withdraw(project_id=project_id, freelancer=user)


@router.get(
    "/projects/{project_id}/applications",
    response_model=ApplicationListResponse,
    summary="List applications for a project (OWNER)",
)
async def list_project_applications(
    project_id: uuid.UUID,
    user: AuthenticatedUser = Depends(require_owner),
    svc: ApplicationService = Depends(_svc),
) -> ApplicationListResponse:
    return await svc.list_for_project(project_id=project_id, owner=user)


@router.post(
    "/projects/{project_id}/applications/{application_id}/accept",
    response_model=ApplicationResponse,
    summary="Accept an application and hire the freelancer (OWNER)",
)
async def accept_application(
    project_id: uuid.UUID,
    application_id: uuid.UUID,
    request: Request,
    user: AuthenticatedUser = Depends(require_owner),
    svc: ApplicationService = Depends(_svc),
) -> ApplicationResponse:
    result = await svc.accept(project_id=project_id, application_id=application_id, owner=user)
    await _invalidate(request, project_id)
    return result


@router.post(
    "/projects/{project_id}/applications/{application_id}/reject",
    response_model=ApplicationResponse,
    summary="Decline an application (OWNER)",
)
async def reject_application(
    project_id: uuid.UUID,
    application_id: uuid.UUID,
    user: AuthenticatedUser = Depends(require_owner),
    svc: ApplicationService = Depends(_svc),
) -> ApplicationResponse:
    return await svc.reject(project_id=project_id, application_id=application_id, owner=user)


@router.post(
    "/projects/{project_id}/hire",
    response_model=ApplicationResponse,
    summary="Hire a matched freelancer directly (OWNER)",
)
async def hire_freelancer(
    project_id: uuid.UUID,
    payload: HireRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_owner),
    svc: ApplicationService = Depends(_svc),
) -> ApplicationResponse:
    result = await svc.hire(
        project_id=project_id,
        freelancer_id=payload.freelancer_id,
        owner=user,
        request_id=get_request_id(request),
    )
    await _invalidate(request, project_id)
    return result
