"""AI Context endpoint matching the Developer Workspace frontend contract."""
from __future__ import annotations

from typing import Any

import uuid

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.project_client import ProjectClient
from app.core.config import Settings
from app.core.database import get_db_session
from app.core.dependencies import (
    AuthContext,
    get_llm_client,
    get_metrics_registry,
    get_project_client,
    get_settings,
    require_any_authenticated,
)
from app.core.exceptions import NotFoundError, ValidationError
from app.core.logging import MetricsRegistry
from app.core.security import get_request_id
from app.services.insight_service import InsightService
from app.services.rag_service import LLMClient
from app.schemas.ai_audit import AuditPRRequest, AuditReportCard

router = APIRouter(prefix="/ai", tags=["AI Context"])


@router.get("/context/{task_id}", summary="Get AI context and findings for task")
async def get_ai_context(
    task_id: str,
    request: Request,
    auth_ctx: AuthContext = Depends(require_any_authenticated),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    project_client: ProjectClient = Depends(get_project_client),
    llm_client: LLMClient = Depends(get_llm_client),
    metrics: MetricsRegistry = Depends(get_metrics_registry),
) -> dict[str, Any]:
    """Map the latest persisted repository insights report to the workspace UI contract.

    Nothing is invented: when the repository has not been indexed/analysed yet the response
    says so (``status: "not_ready"``) with empty findings.
    """
    try:
        project_id = uuid.UUID(task_id)
    except ValueError as exc:
        raise ValidationError("task_id must be a valid project UUID.") from exc

    service = InsightService(
        session=session,
        settings=settings,
        project_client=project_client,
        llm_client=llm_client,
        metrics=metrics,
    )
    try:
        envelope = await service.get_latest_insights(
            project_id=project_id,
            auth_ctx=auth_ctx,
            request_id=get_request_id(request),
        )
    except NotFoundError as exc:
        if exc.error_code != "INDEX_NOT_FOUND":
            raise
        return {
            "status": "not_ready",
            "summary": (
                "No code analysis is available for this project yet. The project owner can index "
                "the repository and generate insights from the project dashboard."
            ),
            "findings": [],
            "relevantFiles": [],
            "approach": [],
        }

    data = envelope.data
    report = data.deterministic_report
    ai = data.ai_summary
    findings: list[str] = []
    if ai is not None:
        findings.extend(ai.high_risk_or_incomplete_areas)
        findings.extend(ai.missing_setup_or_hygiene_signals)
    findings.extend(report.warnings)
    if not report.has_tests:
        findings.append("No automated test files were detected in the repository.")
    if not report.has_readme:
        findings.append("The repository has no README.")

    relevant: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(path: str, score: float, reason: str) -> None:
        if path and path not in seen:
            seen.add(path)
            relevant.append({"path": path, "score": score, "reason": reason})

    if ai is not None:
        for path in ai.likely_entry_points:
            _add(path, 0.9, "Likely entry point")
        for path in ai.evidence_files:
            _add(path, 0.8, "Referenced by the analysis")
    for path in report.test_file_paths[:5]:
        _add(path, 0.6, "Test file")
    for path in report.readme_paths[:2]:
        _add(path, 0.5, "Documentation")
    for path in report.dependency_manifests[:3]:
        _add(path, 0.4, "Dependency manifest")

    languages = ", ".join(
        f"{lang} ({count})" for lang, count in sorted(report.languages_detected.items(), key=lambda kv: -kv[1])[:5]
    )
    summary = (
        ai.architecture_overview
        if ai is not None
        else (
            f"{report.repository_full_name}@{report.branch}: {report.indexed_file_count} indexed files"
            + (f"; languages: {languages}" if languages else "")
            + "."
        )
    )
    approach: list[str] = []
    if report.dependency_manifests:
        approach.append(f"Install dependencies from {', '.join(report.dependency_manifests[:3])}.")
    if report.has_tests:
        approach.append("Run the existing test suite before and after your change.")
    approach.append("Keep changes scoped to the task brief and describe them in your submission notes.")

    return {
        "status": "ready",
        "summary": summary,
        "findings": findings[:10],
        "relevantFiles": relevant[:10],
        "approach": approach,
        "generatedAt": data.generated_at.isoformat(),
        "aiGenerated": data.ai_generated,
        "isStale": report.is_stale,
    }


@router.post(
    "/audit-pr",
    response_model=AuditReportCard,
    status_code=status.HTTP_200_OK,
    summary="Forensic AI audit of Git PR diff against PRD requirements",
)
async def audit_pr(
    payload: AuditPRRequest,
    request: Request,
    auth_ctx: AuthContext = Depends(require_any_authenticated),
) -> AuditReportCard:
    """Evaluate a PR solution using dual-channel AST sanitization and forensic verification."""
    audit_service = getattr(request.app.state, "pr_audit_service", None)
    if audit_service is None:
        from app.services.pr_audit_service import PRAuditService
        audit_service = PRAuditService(request.app.state.settings)
    return await audit_service.audit_pr(payload)

