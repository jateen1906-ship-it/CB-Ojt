"""Schemas for freelancer applications and owner hiring decisions."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.application import ApplicationStatus


class ApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str | None = Field(default=None, max_length=2000)


class HireRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    freelancer_id: uuid.UUID


class ApplicationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    freelancer_id: uuid.UUID
    message: str | None = None
    status: ApplicationStatus
    created_at: datetime
    updated_at: datetime
    project_title: str | None = None


class ApplicationListResponse(BaseModel):
    items: list[ApplicationResponse]
    total: int
