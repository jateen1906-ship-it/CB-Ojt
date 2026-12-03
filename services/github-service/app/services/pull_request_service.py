"""Open and merge a pull request on the owner's connected repo from a freelancer's uploaded zip."""

from __future__ import annotations

import asyncio
import base64
import io
import uuid
import zipfile
from pathlib import PurePosixPath
from typing import Any

import httpx

from app.core.exceptions import GitHubUpstreamError, NotFoundError
from app.core.logging import get_logger
from app.services.github_api_service import GitHubAPIService
from app.services.project_github_service import ProjectGitHubService

logger = get_logger("services.pull_request")

_SKIP = {"node_modules", ".git", "__pycache__", ".venv", "venv", "dist", "build", ".next", "__MACOSX"}
_MAX_FILES = 1000
_API_VERSION = "2022-11-28"


def branch_for(submission_id: uuid.UUID) -> str:
    return f"codebridge/submission-{str(submission_id)[:8]}"


def _zip_files(raw: bytes) -> list[tuple[str, bytes]]:
    zf = zipfile.ZipFile(io.BytesIO(raw))
    out: list[tuple[str, bytes]] = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = info.filename.replace("\\", "/")
        parts = PurePosixPath(name).parts
        if name.startswith("/") or ".." in parts or any(p in _SKIP for p in parts) or parts[-1] == ".DS_Store":
            continue
        out.append((name, zf.read(info)))
    tops = {n.split("/", 1)[0] for n, _ in out}
    if len(tops) == 1 and all("/" in n for n, _ in out):
        out = [(n.split("/", 1)[1], d) for n, d in out]
    return out[:_MAX_FILES]


class PullRequestService:
    def __init__(
        self,
        *,
        project_github: ProjectGitHubService,
        github_api: GitHubAPIService,
        http: httpx.AsyncClient,
        review_service_url: str,
    ) -> None:
        self._project_github = project_github
        self._github_api = github_api
        self._http = http
        self._review_url = review_service_url.rstrip("/")

    async def _gh(self, method: str, path: str, token: str, json: Any | None = None, params: dict | None = None) -> Any:
        res = await self._http.request(
            method,
            path,
            json=json,
            params=params,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": _API_VERSION,
                "User-Agent": "CodeBridge-GitHub-Service",
            },
        )
        if res.status_code == 404:
            raise NotFoundError("GitHub resource not found.", error_code="GITHUB_RESOURCE_NOT_FOUND")
        if res.status_code in (401, 403):
            raise GitHubUpstreamError(
                "GitHub denied this action. Reconnect GitHub with repository write access.",
                error_code="GITHUB_ACCESS_DENIED",
            )
        if res.status_code == 405:
            raise GitHubUpstreamError("The pull request cannot be merged (conflicts or checks).", error_code="PR_NOT_MERGEABLE")
        if res.status_code == 422 and method == "POST" and path.endswith("/git/refs"):
            return None  # branch already exists; caller updates it
        if res.status_code >= 400:
            raise GitHubUpstreamError(f"GitHub API error ({res.status_code}).", error_code="GITHUB_UPSTREAM_ERROR")
        return res.json() if res.content else None

    async def _context(self, project_id: uuid.UUID, auth_ctx: Any, request_id: str) -> tuple[str, str, str, str]:
        connection, repo = await self._project_github._require_owned_active_repo_and_connection(
            project_id=project_id, auth_ctx=auth_ctx, request_id=request_id
        )
        token = self._github_api._decrypt_active_token(connection)
        return token, repo.full_name, repo.default_branch, repo.owner_login

    async def _fetch_zip(self, submission_id: uuid.UUID, bearer: str) -> bytes:
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                res = await client.get(
                    f"{self._review_url}/api/v1/submissions/{submission_id}/artifact/download",
                    headers={"Authorization": f"Bearer {bearer}"},
                )
        except httpx.RequestError as exc:
            raise GitHubUpstreamError("Review service is unreachable.", error_code="REVIEW_SERVICE_UNAVAILABLE") from exc
        if res.status_code == 404:
            raise NotFoundError("This submission has no uploaded code.", error_code="ARTIFACT_NOT_FOUND")
        if res.status_code >= 400:
            raise GitHubUpstreamError("Could not download the submission.", error_code="ARTIFACT_UNAVAILABLE")
        return res.content

    async def find(self, *, project_id: uuid.UUID, submission_id: uuid.UUID, auth_ctx: Any, request_id: str) -> dict | None:
        token, full, _base, owner_login = await self._context(project_id, auth_ctx, request_id)
        pulls = await self._gh(
            "GET", f"/repos/{full}/pulls", token, params={"head": f"{owner_login}:{branch_for(submission_id)}", "state": "all"}
        )
        return self._shape(pulls[0]) if pulls else None

    @staticmethod
    def _shape(pr: dict) -> dict:
        return {
            "number": pr["number"],
            "url": pr.get("html_url"),
            "state": "merged" if pr.get("merged_at") else pr.get("state"),
            "branch": (pr.get("head") or {}).get("ref"),
        }

    async def create(
        self, *, project_id: uuid.UUID, submission_id: uuid.UUID, title: str, auth_ctx: Any, request_id: str
    ) -> dict:
        existing = await self.find(project_id=project_id, submission_id=submission_id, auth_ctx=auth_ctx, request_id=request_id)
        if existing:
            return existing
        token, full, base, _owner = await self._context(project_id, auth_ctx, request_id)
        files = _zip_files(await self._fetch_zip(submission_id, auth_ctx.bearer_token))
        if not files:
            raise GitHubUpstreamError("The uploaded zip has no files to commit.", error_code="EMPTY_ARCHIVE")

        ref = await self._gh("GET", f"/repos/{full}/git/ref/heads/{base}", token)
        base_sha = ref["object"]["sha"]
        base_commit = await self._gh("GET", f"/repos/{full}/git/commits/{base_sha}", token)

        # Text files go inline in the tree (no API call each); binaries are uploaded as blobs
        # concurrently. A sequential blob per file timed out on large (600+ file) uploads.
        sem = asyncio.Semaphore(8)

        async def entry(path: str, data: bytes) -> dict:
            if b"\x00" not in data[:8192]:
                try:
                    return {"path": path, "mode": "100644", "type": "blob", "content": data.decode("utf-8")}
                except UnicodeDecodeError:
                    pass
            async with sem:
                blob = await self._gh(
                    "POST", f"/repos/{full}/git/blobs", token,
                    json={"content": base64.b64encode(data).decode(), "encoding": "base64"},
                )
            return {"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]}

        tree = list(await asyncio.gather(*(entry(p, d) for p, d in files)))
        new_tree = await self._gh(
            "POST", f"/repos/{full}/git/trees", token, json={"base_tree": base_commit["tree"]["sha"], "tree": tree}
        )
        commit = await self._gh(
            "POST", f"/repos/{full}/git/commits", token,
            json={"message": f"CodeBridge submission: {title}", "tree": new_tree["sha"], "parents": [base_sha]},
        )
        branch = branch_for(submission_id)
        created = await self._gh(
            "POST", f"/repos/{full}/git/refs", token, json={"ref": f"refs/heads/{branch}", "sha": commit["sha"]}
        )
        if created is None:
            await self._gh("PATCH", f"/repos/{full}/git/refs/heads/{branch}", token, json={"sha": commit["sha"], "force": True})
        pr = await self._gh(
            "POST", f"/repos/{full}/pulls", token,
            json={
                "title": title[:250],
                "head": branch,
                "base": base,
                "body": f"Delivered through CodeBridge (submission `{submission_id}`). {len(files)} files.",
            },
        )
        logger.info("Opened PR from submission", extra={"project_id": str(project_id), "pr": pr.get("number")})
        return self._shape(pr)

    async def merge(self, *, project_id: uuid.UUID, number: int, auth_ctx: Any, request_id: str) -> dict:
        token, full, _base, _owner = await self._context(project_id, auth_ctx, request_id)
        await self._gh("PUT", f"/repos/{full}/pulls/{number}/merge", token, json={"merge_method": "squash"})
        pr = await self._gh("GET", f"/repos/{full}/pulls/{number}", token)
        return self._shape(pr)
