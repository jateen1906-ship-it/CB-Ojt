"""Submission endpoints mounted under /api/v1/submissions."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.core.dependencies import require_authenticated, require_freelancer
from app.core.exceptions import NotFoundError, ValidationError
from app.core.security import AuthenticatedUser
from app.models import SubmissionStatus
from app.schemas.review import (
    CommentCreateRequest,
    ReviewCommentResponse,
    SubmissionCreateRequest,
    SubmissionListResponse,
    SubmissionResponse,
)
from app.services.review_service import ReviewService

router = APIRouter(prefix="/submissions", tags=["Submissions"])


def _service(request: Request, session: AsyncSession) -> ReviewService:
    return ReviewService(
        session=session,
        project_client=request.app.state.project_client,
        workspace_client=request.app.state.workspace_client,
        telemetry_client=request.app.state.telemetry_client,
    )


@router.post(
    "/projects/{project_id}",
    response_model=SubmissionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_submission(
    project_id: uuid.UUID,
    payload: SubmissionCreateRequest,
    request: Request,
    freelancer: AuthenticatedUser = Depends(require_freelancer),
    session: AsyncSession = Depends(get_db_session),
) -> SubmissionResponse:
    service = _service(request, session)
    return await service.create_submission(
        project_id=project_id,
        payload=payload,
        freelancer=freelancer,
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/projects/{project_id}", response_model=SubmissionListResponse)
async def list_project_submissions(
    project_id: uuid.UUID,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> SubmissionListResponse:
    service = _service(request, session)
    return await service.list_submissions(
        project_id=project_id,
        user=user,
        request_id=getattr(request.state, "request_id", None),
    )




# ---------------------------------------------------------------------------
# Task-oriented endpoints consumed by the freelancer workspace UI.
# "taskId" is the project UUID. These are thin adapters over the real
# submission workflow above; nothing here is simulated.
# ---------------------------------------------------------------------------

_RUN_TTL_SECONDS = 3600
_RUN_CACHE_MAX = 500
# Recent test runs, kept in-process so the UI can poll them. Results are also persisted
# on the submission (test_results_summary) when the freelancer submits.
_RUNS: dict[str, dict[str, Any]] = {}
_RUN_TASKS: set[asyncio.Task[None]] = set()

_SUBMISSION_STATUS_TO_TASK_STATE = {
    SubmissionStatus.SUBMITTED.value: "in_review",
    SubmissionStatus.UNDER_REVIEW.value: "in_review",
    SubmissionStatus.CHANGES_REQUESTED.value: "changes_requested",
    SubmissionStatus.APPROVED.value: "approved",
    SubmissionStatus.REJECTED.value: "rejected",
}


def _parse_task_id(raw: Any) -> uuid.UUID:
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError) as exc:
        raise ValidationError("taskId must be a valid project UUID.", error_code="INVALID_TASK_ID") from exc


def _prune_runs() -> None:
    cutoff = time.time() - _RUN_TTL_SECONDS
    for run_id in [rid for rid, run in _RUNS.items() if run["_created"] < cutoff]:
        _RUNS.pop(run_id, None)
    while len(_RUNS) > _RUN_CACHE_MAX:
        _RUNS.pop(next(iter(_RUNS)))


def _public_run(run: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in run.items() if not key.startswith("_")}


def _latest_run_for_task(task_id: str, user_id: uuid.UUID) -> dict[str, Any] | None:
    runs = [
        run
        for run in _RUNS.values()
        if run["taskId"] == task_id and run["_user_id"] == user_id and run["status"] == "completed"
    ]
    return max(runs, key=lambda run: run["_created"]) if runs else None


def _summarize_run(run: dict[str, Any] | None) -> str | None:
    if not run:
        return None
    lines = [
        f"{item['testId']}: {item['status']} - {item.get('message') or ''}".rstrip(" -")
        for item in run["results"]
    ]
    return "\n".join(lines)[:5000] or None


async def _execute_run(
    *,
    run_id: str,
    project_id: uuid.UUID,
    access_token: str,
    request_id: str | None,
    workspace_client: Any,
) -> None:
    run = _RUNS.get(run_id)
    if run is None:
        return
    try:
        workspace = await workspace_client.get_active_workspace(
            project_id=project_id,
            access_token=access_token,
            request_id=request_id,
        )
        if workspace is None:
            results = [
                {
                    "testId": "workspace",
                    "status": "failed",
                    "message": "No active workspace. Start the project workspace before running checks.",
                }
            ]
        else:
            status_code, body = await workspace_client.run_tests(
                workspace_id=uuid.UUID(str(workspace["id"])),
                access_token=access_token,
                request_id=request_id,
            )
            if status_code == 200:
                passed = bool(body.get("passed"))
                message = str(body.get("summary") or "")
                excerpt = str(body.get("output_excerpt") or "").strip()
                if excerpt and not passed:
                    message = f"{message}\n{excerpt[-1500:]}"
                results = [
                    {
                        "testId": str(body.get("runner") or "tests"),
                        "status": "passed" if passed else "failed",
                        "durationMs": body.get("duration_ms"),
                        "message": message,
                    }
                ]
            else:
                error = body.get("error") if isinstance(body.get("error"), dict) else {}
                message = error.get("message") or body.get("detail") or "Test runner rejected the request."
                results = [{"testId": "test-runner", "status": "failed", "message": str(message)}]
    except Exception:  # pragma: no cover - defensive: a run must never stay "running" forever
        results = [{"testId": "test-runner", "status": "failed", "message": "Test run failed unexpectedly."}]
    run["results"] = results
    run["status"] = "completed"
    run["finishedAt"] = datetime.now(UTC).isoformat()


@router.post(
    "/runs",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run the workspace checks for a task",
)
async def start_submission_run(
    request: Request,
    user: AuthenticatedUser = Depends(require_freelancer),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, str]:
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    project_id = _parse_task_id(body.get("taskId") or body.get("task_id"))
    request_id = getattr(request.state, "request_id", None)
    # Raises 403 unless the caller is the assigned freelancer.
    await _service(request, session)._require_project_member(
        project_id=project_id, user=user, request_id=request_id
    )

    _prune_runs()
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    _RUNS[run_id] = {
        "runId": run_id,
        "taskId": str(project_id),
        "status": "running",
        "results": [],
        "startedAt": datetime.now(UTC).isoformat(),
        "_created": time.time(),
        "_user_id": user.id,
    }
    task = asyncio.create_task(
        _execute_run(
            run_id=run_id,
            project_id=project_id,
            access_token=user.access_token,
            request_id=request_id,
            workspace_client=request.app.state.workspace_client,
        )
    )
    _RUN_TASKS.add(task)
    task.add_done_callback(_RUN_TASKS.discard)
    return {"runId": run_id}


@router.get(
    "/runs/{run_id}",
    summary="Get status and results of a task check run",
)
async def get_submission_run(
    run_id: str,
    user: AuthenticatedUser = Depends(require_authenticated),
) -> dict[str, Any]:
    run = _RUNS.get(run_id)
    if run is None or run["_user_id"] != user.id:
        raise NotFoundError("Test run not found or expired.", error_code="RUN_NOT_FOUND")
    return _public_run(run)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Submit task solution for owner review",
)
@router.post(
    "/",
    status_code=status.HTTP_201_CREATED,
    summary="Submit task solution for owner review (slash)",
    include_in_schema=False,
)
async def submit_solution(
    request: Request,
    freelancer: AuthenticatedUser = Depends(require_freelancer),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    project_id = _parse_task_id(body.get("taskId") or body.get("task_id"))
    notes = str(body.get("notes") or "").strip()
    request_id = getattr(request.state, "request_id", None)

    run = None
    run_id = body.get("runId") or body.get("run_id")
    if run_id and run_id in _RUNS and _RUNS[run_id]["_user_id"] == freelancer.id:
        run = _RUNS[run_id]
    if run is None:
        run = _latest_run_for_task(str(project_id), freelancer.id)

    workspace = await request.app.state.workspace_client.get_active_workspace(
        project_id=project_id,
        access_token=freelancer.access_token,
        request_id=request_id,
    )
    first_line = notes.splitlines()[0].strip() if notes else ""
    payload = SubmissionCreateRequest(
        workspace_id=uuid.UUID(str(workspace["id"])) if workspace else None,
        title=first_line[:200] if len(first_line) >= 3 else "Freelancer submission",
        summary=notes if len(notes) >= 5 else "Submitted for owner review.",
        changes_summary=notes if len(notes) >= 5 else "See submission summary.",
        test_results_summary=_summarize_run(run),
        submit_immediately=True,
    )
    created = await _service(request, session).create_submission(
        project_id=project_id,
        payload=payload,
        freelancer=freelancer,
        request_id=request_id,
    )
    return {
        "submissionId": str(created.id),
        "status": "in_review",
        "versionNumber": created.version_number,
    }


@router.get(
    "/current",
    summary="Get the latest submission state for a task",
)
@router.get(
    "/current/",
    summary="Get the latest submission state for a task (slash)",
    include_in_schema=False,
)
async def get_current_submission_state(
    request: Request,
    taskId: str | None = None,
    task_id: str | None = None,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    project_id = _parse_task_id(taskId or task_id)
    listing = await _service(request, session).list_submissions(
        project_id=project_id,
        user=user,
        request_id=getattr(request.state, "request_id", None),
    )
    latest = next(
        (item for item in listing.items if item.status != SubmissionStatus.WITHDRAWN.value),
        None,
    )
    last_run = _latest_run_for_task(str(project_id), user.id)
    if latest is None or latest.status == SubmissionStatus.DRAFT.value:
        return {"status": "none", "lastRun": _public_run(last_run) if last_run else None}

    decided = [review for review in latest.reviews if review.decided_at is not None]
    feedback = max(decided, key=lambda review: review.decided_at).feedback if decided else None
    return {
        "status": _SUBMISSION_STATUS_TO_TASK_STATE.get(latest.status, "none"),
        "submissionId": str(latest.id),
        "versionNumber": latest.version_number,
        "note": latest.summary,
        "feedback": feedback,
        "testResultsSummary": latest.test_results_summary,
        "submittedAt": latest.submitted_at.isoformat() if latest.submitted_at else None,
        "reviewedAt": latest.reviewed_at.isoformat() if latest.reviewed_at else None,
        "lastRun": _public_run(last_run) if last_run else None,
    }


@router.get("/{submission_id}", response_model=SubmissionResponse)
async def get_submission(
    submission_id: uuid.UUID,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> SubmissionResponse:
    service = _service(request, session)
    return await service.get_submission(
        submission_id=submission_id,
        user=user,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/{submission_id}/submit", response_model=SubmissionResponse)
async def submit_draft(
    submission_id: uuid.UUID,
    request: Request,
    freelancer: AuthenticatedUser = Depends(require_freelancer),
    session: AsyncSession = Depends(get_db_session),
) -> SubmissionResponse:
    service = _service(request, session)
    return await service.submit_draft(
        submission_id=submission_id,
        freelancer=freelancer,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/{submission_id}/withdraw", response_model=SubmissionResponse)
async def withdraw_submission(
    submission_id: uuid.UUID,
    request: Request,
    freelancer: AuthenticatedUser = Depends(require_freelancer),
    session: AsyncSession = Depends(get_db_session),
) -> SubmissionResponse:
    service = _service(request, session)
    return await service.withdraw_submission(
        submission_id=submission_id,
        freelancer=freelancer,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post(
    "/{submission_id}/comments",
    response_model=ReviewCommentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_submission_comment(
    submission_id: uuid.UUID,
    payload: CommentCreateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> ReviewCommentResponse:
    service = _service(request, session)
    return await service.add_comment(
        submission_id=submission_id,
        payload=payload,
        user=user,
        request_id=getattr(request.state, "request_id", None),
    )




