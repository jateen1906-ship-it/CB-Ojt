"""Freelancer application -> owner review -> hire flow."""

from __future__ import annotations

import httpx
import pytest

from tests.conftest import (
    FREELANCER_2_TOKEN,
    FREELANCER_ID,
    FREELANCER_TOKEN,
    OWNER_2_TOKEN,
    OWNER_TOKEN,
    auth_headers,
    create_sample_project,
)


async def _open_project(client: httpx.AsyncClient) -> str:
    project = await create_sample_project(client)
    if project["status"] != "OPEN":
        res = await client.post(f"/api/v1/projects/{project['id']}/publish", headers=auth_headers(OWNER_TOKEN))
        assert res.status_code == 200, res.text
    return project["id"]


@pytest.mark.asyncio
async def test_apply_review_and_accept(client: httpx.AsyncClient) -> None:
    pid = await _open_project(client)

    r1 = await client.post(
        f"/api/v1/projects/{pid}/applications", headers=auth_headers(FREELANCER_TOKEN), json={"message": "Hi"}
    )
    assert r1.status_code == 201, r1.text
    r2 = await client.post(f"/api/v1/projects/{pid}/applications", headers=auth_headers(FREELANCER_2_TOKEN), json={})
    assert r2.status_code == 201, r2.text

    # Other owners and freelancers cannot read the list.
    assert (await client.get(f"/api/v1/projects/{pid}/applications", headers=auth_headers(OWNER_2_TOKEN))).status_code == 403
    assert (await client.get(f"/api/v1/projects/{pid}/applications", headers=auth_headers(FREELANCER_TOKEN))).status_code == 403

    listing = await client.get(f"/api/v1/projects/{pid}/applications", headers=auth_headers(OWNER_TOKEN))
    assert listing.status_code == 200
    assert listing.json()["total"] == 2

    app_id = r1.json()["id"]
    acc = await client.post(f"/api/v1/projects/{pid}/applications/{app_id}/accept", headers=auth_headers(OWNER_TOKEN))
    assert acc.status_code == 200, acc.text
    assert acc.json()["status"] == "ACCEPTED"

    project = await client.get(f"/api/v1/projects/{pid}", headers=auth_headers(OWNER_TOKEN))
    assert project.json()["status"] == "IN_PROGRESS"

    statuses = {a["id"]: a["status"] for a in (await client.get(
        f"/api/v1/projects/{pid}/applications", headers=auth_headers(OWNER_TOKEN)
    )).json()["items"]}
    assert statuses[r2.json()["id"]] == "REJECTED"

    mine = await client.get("/api/v1/applications/mine", headers=auth_headers(FREELANCER_TOKEN))
    assert mine.status_code == 200
    assert mine.json()["items"][0]["status"] == "ACCEPTED"

    # No further applications once hired.
    late = await client.post(f"/api/v1/projects/{pid}/applications", headers=auth_headers(FREELANCER_2_TOKEN), json={})
    assert late.status_code == 409


@pytest.mark.asyncio
async def test_reject_and_direct_hire(client: httpx.AsyncClient) -> None:
    pid = await _open_project(client)
    r = await client.post(f"/api/v1/projects/{pid}/applications", headers=auth_headers(FREELANCER_2_TOKEN), json={})
    rej = await client.post(
        f"/api/v1/projects/{pid}/applications/{r.json()['id']}/reject", headers=auth_headers(OWNER_TOKEN)
    )
    assert rej.status_code == 200 and rej.json()["status"] == "REJECTED"

    hire = await client.post(
        f"/api/v1/projects/{pid}/hire", headers=auth_headers(OWNER_TOKEN), json={"freelancer_id": str(FREELANCER_ID)}
    )
    assert hire.status_code == 200, hire.text
    assert hire.json()["freelancer_id"] == str(FREELANCER_ID)
    project = await client.get(f"/api/v1/projects/{pid}", headers=auth_headers(OWNER_TOKEN))
    assert project.json()["status"] == "IN_PROGRESS"


@pytest.mark.asyncio
async def test_legacy_accept_only_files_application(client: httpx.AsyncClient) -> None:
    pid = await _open_project(client)
    res = await client.post(f"/api/v1/projects/{pid}/accept", headers=auth_headers(FREELANCER_TOKEN))
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "OPEN"
    mine = await client.get("/api/v1/applications/mine", headers=auth_headers(FREELANCER_TOKEN))
    assert mine.json()["items"][0]["status"] == "PENDING"
