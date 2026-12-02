"""Tests for GET /api/v1/github/oauth/authorize initiation and CSRF state creation."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from app.core.security import hash_oauth_state
from app.models.oauth_state import OAuthState
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import (
    MISSING_PROJECT_ID,
    OTHER_OWNER_PROJECT_ID,
    OWNER_ID,
    PROJECT_ID,
    TEST_ADMIN_TOKEN,
    TEST_FREELANCER_TOKEN,
    TEST_OWNER_TOKEN,
    MockIdentityState,
    MockProjectState,
    auth_headers,
)


@pytest.mark.asyncio
async def test_authorize_redirects_owner_and_persists_hashed_state(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    resp = await client.get(
        "/api/v1/github/oauth/authorize",
        params={"project_id": str(PROJECT_ID)},
        headers=auth_headers(TEST_OWNER_TOKEN),
        follow_redirects=False,
    )

    assert resp.status_code == 302
    assert resp.headers.get("cache-control") == "no-store"
    location = resp.headers["location"]
    parsed = urlparse(location)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        "https://github.com/login/oauth/authorize"
    )

    params = parse_qs(parsed.query)
    assert params["client_id"] == ["test-client-id"]
    assert params["redirect_uri"] == ["http://localhost:8000/api/v1/github/oauth/callback"]
    assert params["scope"] == ["repo read:user"]
    assert "client_secret" not in location
    assert "test-client-secret" not in location

    raw_state = params["state"][0]
    assert len(raw_state) >= 32

    rows = (await db_session.execute(select(OAuthState))).scalars().all()
    assert len(rows) == 1
    state_row = rows[0]
    assert state_row.state_hash != raw_state
    assert state_row.state_hash == hash_oauth_state(raw_state)
    assert state_row.owner_id == OWNER_ID
    assert state_row.project_id == PROJECT_ID
    assert state_row.consumed_at is None


@pytest.mark.asyncio
async def test_authorize_rejects_unauthenticated_and_non_owner_roles(
    client: AsyncClient,
) -> None:
    unauth = await client.get(
        "/api/v1/github/oauth/authorize",
        params={"project_id": str(PROJECT_ID)},
        follow_redirects=False,
    )
    assert unauth.status_code == 401
    assert unauth.json()["error"]["code"] == "UNAUTHORIZED"

    for token in (TEST_FREELANCER_TOKEN, TEST_ADMIN_TOKEN):
        forbidden = await client.get(
            "/api/v1/github/oauth/authorize",
            params={"project_id": str(PROJECT_ID)},
            headers=auth_headers(token),
            follow_redirects=False,
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["error"]["code"] == "FORBIDDEN"


@pytest.mark.asyncio
async def test_authorize_rejects_other_owner_project_and_missing_project(
    client: AsyncClient,
) -> None:
    other_owner_proj = await client.get(
        "/api/v1/github/oauth/authorize",
        params={"project_id": str(OTHER_OWNER_PROJECT_ID)},
        headers=auth_headers(TEST_OWNER_TOKEN),
        follow_redirects=False,
    )
    assert other_owner_proj.status_code == 403

    missing_proj = await client.get(
        "/api/v1/github/oauth/authorize",
        params={"project_id": str(MISSING_PROJECT_ID)},
        headers=auth_headers(TEST_OWNER_TOKEN),
        follow_redirects=False,
    )
    assert missing_proj.status_code == 404
    assert missing_proj.json()["error"]["code"] == "PROJECT_NOT_FOUND"


@pytest.mark.asyncio
async def test_authorize_fails_closed_when_project_or_identity_unavailable(
    client: AsyncClient,
    mock_project_state: MockProjectState,
    mock_identity_state: MockIdentityState,
) -> None:
    mock_project_state.force_connect_error = True
    resp = await client.get(
        "/api/v1/github/oauth/authorize",
        params={"project_id": str(PROJECT_ID)},
        headers=auth_headers(TEST_OWNER_TOKEN),
        follow_redirects=False,
    )
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "PROJECT_SERVICE_UNAVAILABLE"
    mock_project_state.force_connect_error = False

    mock_identity_state.force_timeout = True
    resp2 = await client.get(
        "/api/v1/github/oauth/authorize",
        params={"project_id": str(PROJECT_ID)},
        headers=auth_headers(TEST_OWNER_TOKEN),
        follow_redirects=False,
    )
    assert resp2.status_code == 503
    assert resp2.json()["error"]["code"] == "IDENTITY_SERVICE_UNAVAILABLE"



@pytest.mark.asyncio
async def test_authorize_url_returns_json_for_spa_clients(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    resp = await client.get(
        "/api/v1/github/oauth/authorize-url",
        params={"project_id": str(PROJECT_ID)},
        headers=auth_headers(TEST_OWNER_TOKEN),
    )
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    url = resp.json()["authorize_url"]
    parsed = urlparse(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == "https://github.com/login/oauth/authorize"
    assert "test-client-secret" not in url
    rows = (await db_session.execute(select(OAuthState))).scalars().all()
    assert len(rows) == 1

    for token in (TEST_FREELANCER_TOKEN, TEST_ADMIN_TOKEN):
        denied = await client.get(
            "/api/v1/github/oauth/authorize-url",
            params={"project_id": str(PROJECT_ID)},
            headers=auth_headers(token),
        )
        assert denied.status_code == 403
    other = await client.get(
        "/api/v1/github/oauth/authorize-url",
        params={"project_id": str(OTHER_OWNER_PROJECT_ID)},
        headers=auth_headers(TEST_OWNER_TOKEN),
    )
    assert other.status_code == 403


@pytest.mark.asyncio
async def test_callback_failure_redirects_to_frontend_when_configured(
    tmp_path,
    mock_identity_state,
    mock_project_state,
    mock_github_state,
) -> None:
    from app.main import create_app
    from app.models.base import Base
    from httpx import ASGITransport

    from tests.conftest import build_test_settings

    settings = build_test_settings(
        (tmp_path / "cb.db").as_posix(),
        FRONTEND_OAUTH_FAILURE_URL="https://app.example.com/github/connected",
    )
    app = create_app(
        settings=settings,
        identity_transport=mock_identity_state.build_transport(),
        project_transport=mock_project_state.build_transport(),
        github_transport=mock_github_state.build_transport(),
    )
    async with app.state.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            resp = await c.get(
                "/api/v1/github/oauth/callback",
                params={"code": "x", "state": "not-a-real-state-value-000000000000"},
                follow_redirects=False,
            )
    await app.state.engine.dispose()
    assert resp.status_code == 302
    location = resp.headers["location"]
    assert location.startswith("https://app.example.com/github/connected?")
    assert "status=error" in location
