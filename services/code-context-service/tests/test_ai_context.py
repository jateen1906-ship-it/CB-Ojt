"""/ai/context must reflect persisted repository insights, never canned demo content."""

from __future__ import annotations

import httpx
import pytest

from tests.conftest import (
    ASSIGNED_FREELANCER_TOKEN,
    OWNER_TOKEN,
    PROJECT_ID,
    UNASSIGNED_FREELANCER_TOKEN,
    auth_headers,
)


@pytest.mark.asyncio
async def test_ai_context_not_ready_then_backed_by_insights(async_client: httpx.AsyncClient) -> None:
    before = await async_client.get(f"/api/v1/ai/context/{PROJECT_ID}", headers=auth_headers(OWNER_TOKEN))
    assert before.status_code == 200
    assert before.json()["status"] == "not_ready"
    assert before.json()["findings"] == []
    assert "webhook" not in before.text.lower()

    assert (
        await async_client.post(
            f"/api/v1/code-context/projects/{PROJECT_ID}/index", headers=auth_headers(OWNER_TOKEN)
        )
    ).status_code == 201
    assert (
        await async_client.post(
            f"/api/v1/code-context/projects/{PROJECT_ID}/insights/generate", headers=auth_headers(OWNER_TOKEN)
        )
    ).status_code == 201

    ready = await async_client.get(
        f"/api/v1/ai/context/{PROJECT_ID}", headers=auth_headers(ASSIGNED_FREELANCER_TOKEN)
    )
    assert ready.status_code == 200, ready.text
    body = ready.json()
    assert body["status"] == "ready"
    assert body["summary"]
    assert isinstance(body["relevantFiles"], list)

    denied = await async_client.get(
        f"/api/v1/ai/context/{PROJECT_ID}", headers=auth_headers(UNASSIGNED_FREELANCER_TOKEN)
    )
    assert denied.status_code == 403

    invalid = await async_client.get("/api/v1/ai/context/t1", headers=auth_headers(OWNER_TOKEN))
    assert invalid.status_code == 422
