"""Zip upload creates a submission, runs the (static) AI review, and is downloadable by project members."""

from __future__ import annotations

import io
import zipfile

import pytest
from httpx import AsyncClient

from tests.conftest import (
    ASSIGNED_PROJECT_ID,
    FREELANCER_TOKEN,
    OTHER_OWNER_TOKEN,
    OWNER_TOKEN,
    auth_headers,
)


def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_upload_review_and_download(client: AsyncClient) -> None:
    raw = _zip({
        "proj-main/app/main.py": "def handler():\n    return 1\n",
        "proj-main/tests/test_main.py": "def test_ok():\n    assert True\n",
        "proj-main/node_modules/x/index.js": "ignored",
    })
    res = await client.post(
        f"/api/v1/submissions/projects/{ASSIGNED_PROJECT_ID}/upload",
        headers=auth_headers(FREELANCER_TOKEN),
        data={"title": "Fix webhook retries", "summary": "Deduplicate retries by event id."},
        files={"file": ("work.zip", raw, "application/zip")},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    sid = body["submission"]["id"]
    assert body["artifact"]["file_count"] == 2
    review = body["artifact"]["ai_review"]
    assert review["engine"] == "static" and review["has_tests"] is True

    meta = await client.get(f"/api/v1/submissions/{sid}/artifact", headers=auth_headers(OWNER_TOKEN))
    assert meta.status_code == 200 and meta.json()["filename"] == "work.zip"
    dl = await client.get(f"/api/v1/submissions/{sid}/artifact/download", headers=auth_headers(OWNER_TOKEN))
    assert dl.status_code == 200 and dl.content == raw
    assert (await client.get(f"/api/v1/submissions/{sid}/artifact", headers=auth_headers(OTHER_OWNER_TOKEN))).status_code == 403


@pytest.mark.asyncio
async def test_rejects_non_zip_and_unsafe_paths(client: AsyncClient) -> None:
    bad = await client.post(
        f"/api/v1/submissions/projects/{ASSIGNED_PROJECT_ID}/upload",
        headers=auth_headers(FREELANCER_TOKEN),
        data={"title": "Bad upload", "summary": "Not a zip file"},
        files={"file": ("work.zip", b"not a zip", "application/zip")},
    )
    assert bad.status_code == 422
    evil = await client.post(
        f"/api/v1/submissions/projects/{ASSIGNED_PROJECT_ID}/upload",
        headers=auth_headers(FREELANCER_TOKEN),
        data={"title": "Evil upload", "summary": "Path traversal attempt"},
        files={"file": ("work.zip", _zip({"../../etc/passwd": "x"}), "application/zip")},
    )
    assert evil.status_code == 422
