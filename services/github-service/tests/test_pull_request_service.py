"""PullRequestService against a fake GitHub API and fake review-service download."""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from types import SimpleNamespace

import httpx
import pytest

from app.services import pull_request_service as prs


def _zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("repo-main/app.py", "print('hi')\n")
        zf.writestr("repo-main/node_modules/x.js", "skip")
    return buf.getvalue()


class FakeProjectGitHub:
    async def _require_owned_active_repo_and_connection(self, **_: object):
        return SimpleNamespace(), SimpleNamespace(full_name="acme/shop", default_branch="main", owner_login="acme")


class FakeApi:
    def _decrypt_active_token(self, _conn: object) -> str:
        return "gho_test"


@pytest.mark.asyncio
async def test_create_and_merge_pr(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, dict | None]] = []
    state = {"merged": False}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        calls.append((req.method, req.url.path, body))
        p = req.url.path
        if req.method == "GET" and p == "/repos/acme/shop/pulls":
            return httpx.Response(200, json=[])
        if p.endswith("/git/ref/heads/main"):
            return httpx.Response(200, json={"object": {"sha": "base1"}})
        if p.endswith("/git/commits/base1"):
            return httpx.Response(200, json={"tree": {"sha": "tree0"}})
        if p.endswith("/git/blobs"):
            return httpx.Response(201, json={"sha": "blob1"})
        if p.endswith("/git/trees"):
            return httpx.Response(201, json={"sha": "tree1"})
        if p.endswith("/git/commits"):
            return httpx.Response(201, json={"sha": "commit1"})
        if p.endswith("/git/refs"):
            return httpx.Response(201, json={})
        if req.method == "POST" and p.endswith("/pulls"):
            return httpx.Response(201, json={"number": 7, "html_url": "https://github.com/acme/shop/pull/7", "state": "open", "head": {"ref": body["head"]}})
        if p.endswith("/pulls/7/merge"):
            state["merged"] = True
            return httpx.Response(200, json={"merged": True})
        if p.endswith("/pulls/7"):
            return httpx.Response(200, json={"number": 7, "html_url": "u", "state": "closed", "merged_at": "now" if state["merged"] else None, "head": {"ref": "b"}})
        return httpx.Response(500)

    async def fake_fetch(self, submission_id, bearer):  # noqa: ANN001
        return _zip()

    monkeypatch.setattr(prs.PullRequestService, "_fetch_zip", fake_fetch)
    http = httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(handler))
    svc = prs.PullRequestService(project_github=FakeProjectGitHub(), github_api=FakeApi(), http=http, review_service_url="http://review")
    auth = SimpleNamespace(bearer_token="owner-jwt")
    sid = uuid.uuid4()

    pr = await svc.create(project_id=uuid.uuid4(), submission_id=sid, title="Fix it", auth_ctx=auth, request_id="r")
    assert pr["number"] == 7 and pr["branch"] == prs.branch_for(sid)
    tree_call = next(c for c in calls if c[1].endswith("/git/trees"))
    assert [t["path"] for t in tree_call[2]["tree"]] == ["app.py"]

    merged = await svc.merge(project_id=uuid.uuid4(), number=7, auth_ctx=auth, request_id="r")
    assert merged["state"] == "merged"
    await http.aclose()
