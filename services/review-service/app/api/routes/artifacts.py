"""Zip upload of a submission, its AI review, and archive download."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import httpx
from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.core.dependencies import require_authenticated, require_freelancer
from app.core.exceptions import NotFoundError, ValidationError
from app.core.security import AuthenticatedUser
from app.models.artifact import SubmissionArtifact
from app.schemas.review import SubmissionCreateRequest, SubmissionFileInput
from app.services.code_review import ai_review, extract_zip
from app.services.review_service import ReviewService

router = APIRouter(prefix="/submissions", tags=["Submission uploads"])


def _service(request: Request, session: AsyncSession) -> ReviewService:
    return ReviewService(
        session=session,
        project_client=request.app.state.project_client,
        workspace_client=request.app.state.workspace_client,
        telemetry_client=request.app.state.telemetry_client,
    )


def _artifact_view(a: SubmissionArtifact) -> dict:
    return {
        "submission_id": str(a.submission_id),
        "project_id": str(a.project_id),
        "filename": a.filename,
        "size_bytes": a.size_bytes,
        "file_count": a.file_count,
        "ai_status": a.ai_status,
        "ai_review": a.ai_review,
        "created_at": a.created_at.isoformat(),
    }


async def _project_spec(request: Request, project_id: uuid.UUID, token: str, fallback: str) -> str:
    """Title, description and required skills of the project, for the AI reviewer."""
    settings = request.app.state.settings
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            res = await client.get(
                f"{settings.PROJECT_SERVICE_URL.rstrip('/')}/api/v1/projects/{project_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
        if res.status_code == 200:
            p = res.json()
            req = p.get("requirement") or p.get("requirements") or {}
            skills = ", ".join(req.get("required_skills") or p.get("required_skills") or [])
            return "\n".join(
                x
                for x in [
                    f"Title: {p.get('title', '')}",
                    f"Description: {p.get('description', '')}",
                    f"Expected result: {req.get('expected_result', '')}" if req.get("expected_result") else "",
                    f"Required skills: {skills}" if skills else "",
                ]
                if x
            )
    except Exception:
        pass
    return fallback


@router.post(
    "/projects/{project_id}/upload",
    status_code=status.HTTP_201_CREATED,
    summary="Upload the delivery as a .zip; creates a submission and runs the AI review (FREELANCER)",
)
async def upload_submission(
    project_id: uuid.UUID,
    request: Request,
    file: UploadFile = File(...),
    title: str = Form(...),
    summary: str = Form(...),
    commit_message: str | None = Form(default=None),
    freelancer: AuthenticatedUser = Depends(require_freelancer),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    settings = request.app.state.settings
    name = (file.filename or "submission.zip").strip()
    if not name.lower().endswith(".zip"):
        raise ValidationError("Upload a .zip file.")
    raw = await file.read(settings.MAX_UPLOAD_BYTES + 1)
    if len(raw) > settings.MAX_UPLOAD_BYTES:
        raise ValidationError(f"The zip must be {settings.MAX_UPLOAD_BYTES // (1024 * 1024)} MB or smaller.")
    files = extract_zip(raw)

    paths = [f.path for f in files]
    listed = paths[:200]
    changes = f"Uploaded {name} with {len(files)} files."
    if commit_message:
        changes += f"\n\n{commit_message.strip()}"
    payload = SubmissionCreateRequest(
        title=title,
        summary=summary,
        changes_summary=changes,
        submit_immediately=True,
        files=[SubmissionFileInput(file_path=p[:500], change_type="ADDED") for p in listed],
    )
    service = _service(request, session)
    submission = await service.create_submission(
        project_id=project_id,
        payload=payload,
        freelancer=freelancer,
        request_id=getattr(request.state, "request_id", None),
    )

    spec = await _project_spec(request, project_id, freelancer.access_token, fallback=f"{title}\n{summary}")
    review = await ai_review(files, spec=spec, api_key=settings.GEMINI_API_KEY, model=settings.GEMINI_MODEL)

    artifact = SubmissionArtifact(
        submission_id=submission.id,
        project_id=project_id,
        filename=name[:255],
        size_bytes=len(raw),
        file_count=len(files),
        content=raw,
        ai_status="COMPLETED",
        ai_review=review,
        created_at=datetime.now(UTC),
    )
    session.add(artifact)
    await session.commit()
    return {"submission": submission.model_dump(mode="json"), "artifact": _artifact_view(artifact)}


async def _load_artifact(
    request: Request, session: AsyncSession, submission_id: uuid.UUID, user: AuthenticatedUser
) -> SubmissionArtifact:
    # Reuses the submission's membership check (project owner or assigned freelancer).
    await _service(request, session).get_submission(
        submission_id=submission_id, user=user, request_id=getattr(request.state, "request_id", None)
    )
    artifact = (
        await session.execute(select(SubmissionArtifact).where(SubmissionArtifact.submission_id == submission_id))
    ).scalar_one_or_none()
    if artifact is None:
        raise NotFoundError("This submission has no uploaded code.", error_code="ARTIFACT_NOT_FOUND")
    return artifact


@router.get("/{submission_id}/artifact", summary="Uploaded zip metadata and AI review")
async def get_artifact(
    submission_id: uuid.UUID,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    return _artifact_view(await _load_artifact(request, session, submission_id, user))


@router.get("/{submission_id}/artifact/download", summary="Download the uploaded zip")
async def download_artifact(
    submission_id: uuid.UUID,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    artifact = await _load_artifact(request, session, submission_id, user)
    safe = "".join(c for c in artifact.filename if c.isalnum() or c in "._-") or "submission.zip"
    return Response(
        content=artifact.content,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{safe}"'},
    )
