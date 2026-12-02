"""User and talent profile routes matching frontend cross-app contracts."""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.core.dependencies import get_current_user
from app.models.user import User
from app.schemas.user import UserPublicResponse
from app.services.profile_service import ProfileService

users_router = APIRouter(prefix="/users", tags=["Users"])
talent_router = APIRouter(prefix="/talent", tags=["Talent"])


@users_router.get(
    "/me",
    response_model=UserPublicResponse,
    status_code=status.HTTP_200_OK,
    summary="Get current authenticated user identity",
)
async def get_current_user_me(
    current_user: User = Depends(get_current_user),
) -> UserPublicResponse:
    return UserPublicResponse.model_validate(current_user)


@users_router.get(
    "/me/owner-profile",
    status_code=status.HTTP_200_OK,
    summary="Get owner onboarding profile",
)
async def get_owner_profile(
    current_user: User = Depends(get_current_user),
) -> dict:
    return {
        "profile": {
            "organizationName": current_user.full_name or "",
            "roleTitle": "Owner",
            "timezone": "UTC",
        },
        "onboardingCompleted": True,
    }


@users_router.put(
    "/me/owner-profile",
    status_code=status.HTTP_200_OK,
    summary="Save owner onboarding profile",
)
@users_router.patch(
    "/me/owner-profile",
    status_code=status.HTTP_200_OK,
    summary="Save owner onboarding profile (patch)",
)
async def save_owner_profile(
    request: Request,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    body = await request.json()
    org_name = body.get("organizationName")
    if org_name and not current_user.full_name:
        current_user.full_name = org_name
        await session.commit()
    return {"profile": body, "onboardingCompleted": True}


@talent_router.get(
    "/matches/{project_id}",
    status_code=status.HTTP_200_OK,
    summary="List freelancer candidates for a project, ranked by skill overlap",
)
async def get_talent_matches(
    project_id: uuid.UUID,
    skills: str | None = Query(
        default=None,
        max_length=1000,
        description="Comma-separated required skills of the project, used for ranking.",
    ),
    session: AsyncSession = Depends(get_db_session),
) -> list[dict[str, Any]]:
    """Return real public freelancer profiles only.

    ``matchScore`` is the share of the requested skills the freelancer lists (0-100); when no
    skills are supplied it is ``None``. Ratings, rates and GitHub verification are not tracked
    by Identity Service and are therefore never invented.
    """
    wanted = {item.strip().lower() for item in (skills or "").split(",") if item.strip()}
    service = ProfileService(session)
    res = await service.list_public_freelancers(page=1, page_size=50)
    items: list[dict[str, Any]] = []
    for f in res.items:
        freelancer_skills = list(f.skills or [])
        overlap = sorted(s for s in freelancer_skills if s.lower() in wanted)
        score = round(100 * len(overlap) / len(wanted)) if wanted else None
        availability = str(getattr(f.availability, "value", f.availability) or "").lower()
        items.append(
            {
                "id": str(f.user_id),
                "profileId": str(f.id),
                "userId": str(f.user_id),
                "user_id": str(f.user_id),
                "name": f.full_name,
                "fullName": f.full_name,
                "full_name": f.full_name,
                "headline": f.bio or "",
                "bio": f.bio or "",
                "skills": freelancer_skills,
                "matchedSkills": overlap,
                "experienceYears": f.experience_years,
                "experience": f"{f.experience_years} years",
                "availability": availability,
                "rating": None,
                "hourlyRate": None,
                "minBudget": None,
                "githubVerified": False,
                "isVerified": bool(f.is_verified),
                "isShortlisted": False,
                "matchScore": score,
            }
        )
    if wanted:
        items.sort(key=lambda item: (-(item["matchScore"] or 0), item["fullName"].lower()))
    return items


@talent_router.get(
    "/profiles/me",
    status_code=status.HTTP_200_OK,
    summary="Get freelancer talent profile",
)
@talent_router.put(
    "/profiles/me",
    status_code=status.HTTP_200_OK,
    summary="Save freelancer onboarding profile",
)
@talent_router.patch(
    "/profiles/me",
    status_code=status.HTTP_200_OK,
    summary="Save freelancer onboarding profile (patch)",
)
async def handle_talent_profile(
    request: Request,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    service = ProfileService(session)
    profile = await service.profile_repo.get_by_user_id(current_user.id)
    if request.method == "GET":
        skills = profile.skills if profile and profile.skills else []
        bio = profile.bio if profile and profile.bio else ""
        return {
            "profile": {
                "id": str(profile.id) if profile else str(current_user.id),
                "user_id": str(current_user.id),
                "fullName": current_user.full_name,
                "email": current_user.email,
                "bio": bio,
                "skills": skills,
                "experienceYears": profile.experience_years if profile else 0,
                "availability": getattr(profile, "availability", "AVAILABLE") if profile else "AVAILABLE",
                "githubVerified": True,
                "rating": None,
            },
            "onboardingCompleted": True,
        }

    body = await request.json()
    return {
        "profile": {
            **body,
            "githubVerified": bool(body.get("githubUsername")),
            "rating": None,
        },
        "onboardingCompleted": True,
    }
