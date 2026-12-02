"""Tests for the task-oriented /api/v1/workspaces contract used by the Developer Workspace UI."""

from __future__ import annotations

import shutil

import pytest
from app.main import create_app
from app.models.base import Base
from httpx import ASGITransport, AsyncClient

from tests.conftest import (
    ASSIGNED_PROJECT_ID,
    TEST_ADMIN_TOKEN,
    TEST_FREELANCER_TOKEN,
    TEST_OTHER_FREELANCER_TOKEN,
    TEST_OWNER_TOKEN,
    auth_headers,
    build_test_settings,
)

BASE = f"/api/v1/workspaces/{ASSIGNED_PROJECT_ID}"


@pytest.mark.asyncio
async def test_task_workspace_lifecycle_and_real_files(client: AsyncClient) -> None:
    idle = await client.get(BASE, headers=auth_headers(TEST_FREELANCER_TOKEN))
    assert idle.status_code == 200
    assert idle.json()["status"] == "idle"

    no_files = await client.get(f"{BASE}/files", headers=auth_headers(TEST_FREELANCER_TOKEN))
    assert no_files.status_code == 404

    started = await client.post(f"{BASE}/start", headers=auth_headers(TEST_FREELANCER_TOKEN))
    assert started.status_code == 200, started.text
    body = started.json()
    assert body["status"] == "running"
    assert body["workspaceId"]

    files = await client.get(f"{BASE}/files", headers=auth_headers(TEST_FREELANCER_TOKEN))
    assert files.status_code == 200
    paths = {item["path"] for item in files.json()["items"] if item["type"] == "file"}
    assert {"README.md", "app/main.py", "requirements.txt"} <= paths

    readme = await client.get(
        f"{BASE}/files/content", params={"path": "README.md"}, headers=auth_headers(TEST_OWNER_TOKEN)
    )
    assert readme.status_code == 200
    assert readme.json()["content"] == "# Sample API\n"
    assert readme.json()["language"] == "markdown"

    saved = await client.put(
        f"{BASE}/files/content",
        json={"path": "app/main.py", "content": "print('edited')\n"},
        headers=auth_headers(TEST_FREELANCER_TOKEN),
    )
    assert saved.status_code == 200, saved.text
    reread = await client.get(
        f"{BASE}/files/content", params={"path": "app/main.py"}, headers=auth_headers(TEST_FREELANCER_TOKEN)
    )
    assert reread.json()["content"] == "print('edited')\n"

    # Owner and admin can read but never write; other freelancers have no access at all.
    owner_write = await client.put(
        f"{BASE}/files/content", json={"path": "x.py", "content": ""}, headers=auth_headers(TEST_OWNER_TOKEN)
    )
    assert owner_write.status_code == 403
    admin_write = await client.put(
        f"{BASE}/files/content", json={"path": "x.py", "content": ""}, headers=auth_headers(TEST_ADMIN_TOKEN)
    )
    assert admin_write.status_code == 403
    for path in ("", "/files", "/files/content?path=README.md"):
        denied = await client.get(f"{BASE}{path}", headers=auth_headers(TEST_OTHER_FREELANCER_TOKEN))
        assert denied.status_code == 403, path

    # Path traversal and VCS internals are rejected.
    for bad in ("../secrets.txt", "app/../../x", ".git/config"):
        traversal = await client.put(
            f"{BASE}/files/content", json={"path": bad, "content": "x"}, headers=auth_headers(TEST_FREELANCER_TOKEN)
        )
        assert traversal.status_code == 422, bad

    stopped = await client.post(f"{BASE}/stop", headers=auth_headers(TEST_FREELANCER_TOKEN))
    assert stopped.json()["status"] == "stopped"
    blocked = await client.put(
        f"{BASE}/files/content", json={"path": "a.py", "content": ""}, headers=auth_headers(TEST_FREELANCER_TOKEN)
    )
    assert blocked.status_code == 409

    restarted = await client.post(f"{BASE}/start", headers=auth_headers(TEST_FREELANCER_TOKEN))
    assert restarted.json()["status"] == "running"
    assert restarted.json()["workspaceId"] == body["workspaceId"]

    reset = await client.post(f"{BASE}/reset", headers=auth_headers(TEST_FREELANCER_TOKEN))
    assert reset.status_code == 200
    restored = await client.get(
        f"{BASE}/files/content", params={"path": "app/main.py"}, headers=auth_headers(TEST_FREELANCER_TOKEN)
    )
    assert restored.json()["content"] == "print('hello workspace')\n"


@pytest.mark.asyncio
async def test_snapshot_is_restored_when_host_storage_was_wiped(client: AsyncClient, tmp_path) -> None:
    started = await client.post(f"{BASE}/start", headers=auth_headers(TEST_FREELANCER_TOKEN))
    assert started.status_code == 200
    ws_dir = tmp_path / "workspaces" / started.json()["workspaceId"]
    assert ws_dir.is_dir()
    shutil.rmtree(ws_dir)  # simulate ephemeral disk loss after a redeploy

    files = await client.get(f"{BASE}/files", headers=auth_headers(TEST_FREELANCER_TOKEN))
    assert files.status_code == 200
    assert any(item["path"] == "README.md" for item in files.json()["items"])
    assert ws_dir.is_dir()


@pytest.mark.asyncio
async def test_invalid_task_id_is_rejected(client: AsyncClient) -> None:
    response = await client.get("/api/v1/workspaces/t1", headers=auth_headers(TEST_FREELANCER_TOKEN))
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_host_test_execution_blocked_outside_dev(
    tmp_path, mock_identity_state, mock_project_state, mock_github_state, mock_docker_adapter
) -> None:
    settings = build_test_settings(tmp_path, WORKSPACE_ALLOW_HOST_TEST_EXECUTION=False)
    app = create_app(
        settings=settings,
        identity_transport=mock_identity_state.build_transport(),
        project_transport=mock_project_state.build_transport(),
        github_transport=mock_github_state.build_transport(),
        docker_adapter=mock_docker_adapter,
    )
    async with app.state.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            started = await c.post(f"{BASE}/start", headers=auth_headers(TEST_FREELANCER_TOKEN))
            ws_id = started.json()["workspaceId"]
            run = await c.post(
                f"/api/v1/workspace/{ws_id}/run-tests",
                json={"runner": "unittest"},
                headers=auth_headers(TEST_FREELANCER_TOKEN),
            )
            assert run.status_code == 409
            assert run.json()["error"]["code"] == "TEST_RUNTIME_UNAVAILABLE"
    await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_docker_mode_runs_tests_inside_container(
    tmp_path, mock_identity_state, mock_project_state, mock_github_state
) -> None:
    from app.services.docker_adapter import MockDockerAdapter

    class ExecAdapter(MockDockerAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, list[str], int]] = []

        async def exec_in_container(self, container_id, cmd, *, timeout_seconds):
            self.calls.append((container_id, cmd, timeout_seconds))
            return 0, b"1 passed", False

    adapter = ExecAdapter()
    settings = build_test_settings(tmp_path, WORKSPACE_DOCKER_MODE="docker")
    app = create_app(
        settings=settings,
        identity_transport=mock_identity_state.build_transport(),
        project_transport=mock_project_state.build_transport(),
        github_transport=mock_github_state.build_transport(),
        docker_adapter=adapter,
    )
    async with app.state.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            started = await c.post(f"{BASE}/start", headers=auth_headers(TEST_FREELANCER_TOKEN))
            ws_id = started.json()["workspaceId"]
            run = await c.post(
                f"/api/v1/workspace/{ws_id}/run-tests",
                json={"runner": "pytest", "target_path": "app", "timeout_seconds": 20},
                headers=auth_headers(TEST_FREELANCER_TOKEN),
            )
            assert run.status_code == 200, run.text
            assert run.json()["passed"] is True
    await app.state.engine.dispose()
    assert len(adapter.calls) == 1
    _, cmd, timeout = adapter.calls[0]
    assert cmd == ["python", "-m", "pytest", "-q", "app"]
    assert timeout == 20
