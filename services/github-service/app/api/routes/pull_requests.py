"""Owner actions: open a PR from a freelancer's uploaded zip, and merge it."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.github_client import GitHubHTTPClient
from app.clients.project_client import ProjectClient
from app.core.config import Settings
from app.core.database import get_db_session
from app.core.dependencies import (
    AuthContext,
    get_encryption_service,
    get_github_client,
    get_project_client,
    get_settings,
    require_owner,
)
from app.core.encryption import TokenEncryptionService
from app.core.security import get_request_id
from app.services.github_api_service import GitHubAPIService
from app.services.project_github_service import ProjectGitHubService
from app.services.pull_request_service import PullRequestService

router = APIRouter(prefix="/projects/{project_id}/github/pull-requests", tags=["Project GitHub PRs"])


class CreatePullRequest(BaseModel):
    submission_id: uuid.UUID
    title: str = Field(default="CodeBridge delivery", min_length=3, max_length=250)


def _svc(
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    encryption_service: TokenEncryptionService = Depends(get_encryption_service),
    project_client: ProjectClient = Depends(get_project_client),
    github_client: GitHubHTTPClient = Depends(get_github_client),
) -> PullRequestService:
    api = GitHubAPIService(settings=settings, encryption_service=encryption_service, github_client=github_client)
    project_github = ProjectGitHubService(
        session=session, settings=settings, project_client=project_client, github_api_service=api
    )
    return PullRequestService(
        project_github=project_github,
        github_api=api,
        http=github_client._require_client(),
        review_service_url=settings.REVIEW_SERVICE_URL,
    )


@router.get("", summary="Find the PR opened for a submission (OWNER)")
async def find_pull_request(
    project_id: uuid.UUID,
    submission_id: uuid.UUID,
    request: Request,
    auth_ctx: AuthContext = Depends(require_owner),
    svc: PullRequestService = Depends(_svc),
) -> dict:
    pr = await svc.find(project_id=project_id, submission_id=submission_id, auth_ctx=auth_ctx, request_id=get_request_id(request))
    return {"pull_request": pr}


@router.post("", summary="Open a PR on the connected repo from the submission's zip (OWNER)")
async def create_pull_request(
    project_id: uuid.UUID,
    payload: CreatePullRequest,
    request: Request,
    auth_ctx: AuthContext = Depends(require_owner),
    svc: PullRequestService = Depends(_svc),
) -> dict:
    pr = await svc.create(
        project_id=project_id,
        submission_id=payload.submission_id,
        title=payload.title,
        auth_ctx=auth_ctx,
        request_id=get_request_id(request),
    )
    return {"pull_request": pr}


@router.post("/{number}/merge", summary="Squash-merge the PR (OWNER)")
async def merge_pull_request(
    project_id: uuid.UUID,
    number: int,
    request: Request,
    auth_ctx: AuthContext = Depends(require_owner),
    svc: PullRequestService = Depends(_svc),
) -> dict:
    pr = await svc.merge(project_id=project_id, number=number, auth_ctx=auth_ctx, request_id=get_request_id(request))
    return {"pull_request": pr}
