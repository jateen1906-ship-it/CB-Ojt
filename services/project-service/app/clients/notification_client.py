"""Best-effort internal notification emitter (never fails the caller)."""

from __future__ import annotations

import uuid

import httpx

from app.core.logging import get_logger

logger = get_logger("clients.notification")


async def notify(
    *,
    base_url: str,
    service_key: str,
    user_id: uuid.UUID,
    event_type: str,
    title: str,
    message: str,
    project_id: uuid.UUID,
    idempotency_key: str,
) -> None:
    try:
        async with httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=5.0) as client:
            await client.post(
                "/api/v1/notifications/events",
                headers={"X-Service-Key": service_key},
                json={
                    "user_id": str(user_id),
                    "event_type": event_type,
                    "title": title,
                    "message": message,
                    "resource_type": "project",
                    "resource_id": str(project_id),
                    "idempotency_key": idempotency_key,
                    "send_email": True,
                },
            )
    except Exception:
        logger.warning("Notification emission failed softly", extra={"event": event_type})
