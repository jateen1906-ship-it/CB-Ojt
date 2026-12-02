"""Tests for the task-oriented submission endpoints used by the freelancer workspace UI."""

from __future__ import annotations

import asyncio
import json
import uuid

import httpx
import pytest
from app.clients.workspace_client import WorkspaceClient
from httpx import AsyncClient

from tests.conftest import (
    ASSIGNED_PROJECT_ID,
    FREELANCER_TOKEN,
    OTHER_FREELANCER_TOKEN,
    OWNER_TOKEN,
    auth_headers,
)

WORKSPACE_ID = uuid.UUID("eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee")


def _install_workspace(app, *, has_workspace: bool, passed: bool = True) -> list[dict]:
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({"method": request.method, "path": request.url.path})
        if request.url.path == f"/api/v1/workspace/projects/{ASSIGNED_PROJECT_ID}":
            items = (
                [{"id": str(WORKSPACE_ID), "project_id": str(ASSIGNED_PROJECT_ID), "status": "RUNNING"}]
                if has_workspace
                else []
            )
            return httpx.Response(200, json={"items": items, "total": len(items)})
        if request.url.path == f"/api/v1/workspace/{WORKSPACE_ID}/run-tests":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "runner": body["runner"],
                    "passed": passed,
                    "exit_code": 0 if passed else 1,
                    "duration_ms": 12.5,
                    "summary": f"{body['runner']} {'passed' if passed else 'failed'}",
                    "output_excerpt": "" if passed else "1 failed",
                },
            )
        if request.url.path == f"/api/v1/workspace/{WORKSPACE_ID}":
            return httpx.Response(200, json={"id": str(WORKSPACE_ID), "project_id": str(ASSIGNED_PROJECT_ID)})
        return httpx.Response(404)

    app.state.workspace_client = WorkspaceClient(
        base_url="http://workspace-test.local:8005",
        timeout_seconds=5.0,
        transport=httpx.MockTransport(handler),
    )
    return calls


async def _wait_for_run(client: AsyncClient, run_id: str, token: str) -> dict:
    for _ in range(50):
        response = await client.get(f"/api/v1/submissions/runs/{run_id}", headers=auth_headers(token))
        assert response.status_code == 200
        body = response.json()
        if body["status"] == "completed":
            return body
        await asyncio.sleep(0.02)
    raise AssertionError("run did not complete")


@pytest.mark.asyncio
async def test_run_without_workspace_reports_failure(app, client: AsyncClient) -> None:
    _install_workspace(app, has_workspace=False)
    started = await client.post(
        "/api/v1/submissions/runs",
        json={"taskId": str(ASSIGNED_PROJECT_ID)},
        headers=auth_headers(FREELANCER_TOKEN),
    )
    assert started.status_code == 202
    run = await _wait_for_run(client, started.json()["runId"], FREELANCER_TOKEN)
    assert run["results"][0]["status"] == "failed"
    assert "No active workspace" in run["results"][0]["message"]
    assert "_user_id" not in run


@pytest.mark.asyncio
async def test_run_submit_and_current_state_round_trip(app, client: AsyncClient) -> None:
    calls = _install_workspace(app, has_workspace=True, passed=True)

    started = await client.post(
        "/api/v1/submissions/runs",
        json={"taskId": str(ASSIGNED_PROJECT_ID)},
        headers=auth_headers(FREELANCER_TOKEN),
    )
    run = await _wait_for_run(client, started.json()["runId"], FREELANCER_TOKEN)
    assert run["results"][0]["status"] == "passed"
    assert any(call["path"].endswith("/run-tests") for call in calls)

    # Another user cannot read this run.
    foreign = await client.get(
        f"/api/v1/submissions/runs/{run['runId']}", headers=auth_headers(OTHER_FREELANCER_TOKEN)
    )
    assert foreign.status_code == 404

    before = await client.get(
        f"/api/v1/submissions/current?taskId={ASSIGNED_PROJECT_ID}",
        headers=auth_headers(FREELANCER_TOKEN),
    )
    assert before.status_code == 200
    assert before.json()["status"] == "none"

    submitted = await client.post(
        "/api/v1/submissions",
        json={"taskId": str(ASSIGNED_PROJECT_ID), "notes": "Fixed webhook dedupe\nAdded regression tests."},
        headers=auth_headers(FREELANCER_TOKEN),
    )
    assert submitted.status_code == 201, submitted.text
    submission_id = submitted.json()["submissionId"]

    listing = await client.get(
        f"/api/v1/submissions/projects/{ASSIGNED_PROJECT_ID}", headers=auth_headers(OWNER_TOKEN)
    )
    assert listing.status_code == 200
    item = listing.json()["items"][0]
    assert item["id"] == submission_id
    assert item["title"] == "Fixed webhook dedupe"
    assert item["workspace_id"] == str(WORKSPACE_ID)
    assert "pytest: passed" in item["test_results_summary"]

    current = await client.get(
        f"/api/v1/submissions/current?taskId={ASSIGNED_PROJECT_ID}",
        headers=auth_headers(FREELANCER_TOKEN),
    )
    assert current.json()["status"] == "in_review"
    assert current.json()["submissionId"] == submission_id

    decision = await client.post(
        f"/api/v1/review/submissions/{submission_id}/decision",
        json={"decision": "CHANGES_REQUESTED", "feedback": "Please also handle retries.", "checklist_passed": False},
        headers=auth_headers(OWNER_TOKEN),
    )
    assert decision.status_code == 200, decision.text

    after = await client.get(
        f"/api/v1/submissions/current?taskId={ASSIGNED_PROJECT_ID}",
        headers=auth_headers(FREELANCER_TOKEN),
    )
    assert after.json()["status"] == "changes_requested"
    assert after.json()["feedback"] == "Please also handle retries."


@pytest.mark.asyncio
async def test_task_endpoints_enforce_assignment_and_validation(app, client: AsyncClient) -> None:
    _install_workspace(app, has_workspace=False)
    for method, path, body in (
        ("POST", "/api/v1/submissions/runs", {"taskId": str(ASSIGNED_PROJECT_ID)}),
        ("POST", "/api/v1/submissions", {"taskId": str(ASSIGNED_PROJECT_ID), "notes": "Sneaky submit"}),
    ):
        response = await client.request(method, path, json=body, headers=auth_headers(OTHER_FREELANCER_TOKEN))
        assert response.status_code == 403, (path, response.text)

    current = await client.get(
        f"/api/v1/submissions/current?taskId={ASSIGNED_PROJECT_ID}",
        headers=auth_headers(OTHER_FREELANCER_TOKEN),
    )
    assert current.status_code == 403

    owner_submit = await client.post(
        "/api/v1/submissions",
        json={"taskId": str(ASSIGNED_PROJECT_ID), "notes": "Owner cannot submit"},
        headers=auth_headers(OWNER_TOKEN),
    )
    assert owner_submit.status_code == 403

    bad = await client.post(
        "/api/v1/submissions/runs", json={"taskId": "t1"}, headers=auth_headers(FREELANCER_TOKEN)
    )
    assert bad.status_code == 422
