"""Payment & simulated escrow endpoints mounted under /api/v1/payment."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.core.dependencies import require_authenticated, require_owner_or_admin
from app.core.exceptions import ConflictError, ForbiddenError, ValidationError
from app.models.payment import EscrowMilestone, EscrowPayment
from app.core.security import AuthenticatedUser
from app.schemas.payment import (
    AutoReleaseExecutionRequest,
    AutoReleaseExecutionResponse,
    CreateEscrowRequest,
    DeveloperTdsSummaryResponse,
    EscrowActionRequest,
    EscrowListResponse,
    EscrowPaymentResponse,
    EscrowTransactionResponse,
    FundEscrowRequest,
    MilestoneOrderCreateRequest,
    MilestoneOrderResponse,
    MilestoneRefundRequest,
    MilestoneRefundResponse,
    MilestoneReleaseResponse,
    MilestoneVerifyRequest,
    MilestoneVerifyResponse,
    RefundEscrowRequest,
    WebhookResponse,
)
from app.services.payment_service import PaymentService

router = APIRouter(prefix="/payment", tags=["Payment & Escrow"])


def _service(request: Request, session: AsyncSession) -> PaymentService:
    return PaymentService(
        session=session,
        project_client=request.app.state.project_client,
        review_client=request.app.state.review_client,
        telemetry_client=request.app.state.telemetry_client,
        razorpay_client=getattr(request.app.state, "razorpay_client", None),
    )


@router.get("/summary", response_model=None)
async def get_payment_summary(
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    """Return consolidated payment & escrow summary for authenticated user (not cached: it must
    reflect escrow transitions immediately)."""
    stmt = select(EscrowPayment).order_by(EscrowPayment.created_at.desc()).limit(200)
    if user.role == "OWNER":
        stmt = stmt.where(EscrowPayment.owner_id == user.id)
    elif user.role == "FREELANCER":
        stmt = stmt.where(EscrowPayment.freelancer_id == user.id)
    escrows = list((await session.execute(stmt)).scalars().all())

    now = datetime.now(UTC)
    totals = {"CREATED": 0.0, "FUNDED": 0.0, "HELD": 0.0, "RELEASE_PENDING": 0.0, "RELEASED": 0.0, "REFUNDED": 0.0}
    released_this_month = 0.0
    for escrow in escrows:
        amount = float(escrow.amount)
        if escrow.status in totals:
            totals[escrow.status] += amount
        released = escrow.released_at
        if escrow.status == "RELEASED" and released is not None:
            released = released if released.tzinfo else released.replace(tzinfo=UTC)
            if released.year == now.year and released.month == now.month:
                released_this_month += amount

    currencies = {escrow.currency for escrow in escrows}
    held = totals["FUNDED"] + totals["HELD"]
    summary = {
        "total_spent": totals["RELEASED"],
        "total_escrow": held + totals["RELEASE_PENDING"],
        "held_amount": held,
        "released_amount": totals["RELEASED"],
        "refunded_amount": totals["REFUNDED"],
        "active_escrows": sum(
            1 for escrow in escrows if escrow.status in {"CREATED", "FUNDED", "HELD", "RELEASE_PENDING"}
        ),
        "currency": currencies.pop() if len(currencies) == 1 else "INR",
        "transactions_count": len(escrows),
        "authorized": totals["CREATED"],
        "held": held,
        "pendingRelease": totals["RELEASE_PENDING"],
        "released": totals["RELEASED"],
        "releasedThisMonth": released_this_month,
        "items": [
            {
                "id": str(escrow.id),
                "projectId": str(escrow.project_id),
                "projectTitle": None,
                "amount": float(escrow.amount),
                "currency": escrow.currency,
                "status": escrow.status.lower(),
            }
            for escrow in escrows[:50]
        ],
    }
    return summary


@router.post(
    "/projects/{project_id}/escrow",
    response_model=EscrowPaymentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_escrow(
    project_id: uuid.UUID,
    payload: CreateEscrowRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: AuthenticatedUser = Depends(require_owner_or_admin),
    session: AsyncSession = Depends(get_db_session),
) -> EscrowPaymentResponse:
    return await _service(request, session).create_escrow(
        project_id=project_id,
        payload=payload,
        actor=actor,
        idempotency_key=idempotency_key,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/escrows/{escrow_id}/fund", response_model=EscrowPaymentResponse)
async def fund_escrow(
    escrow_id: uuid.UUID,
    payload: FundEscrowRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: AuthenticatedUser = Depends(require_owner_or_admin),
    session: AsyncSession = Depends(get_db_session),
) -> EscrowPaymentResponse:
    service = _service(request, session)
    if service.razorpay_live and actor.role != "ADMIN":
        raise ConflictError(
            "Pay through Razorpay Checkout to fund this escrow.", error_code="RAZORPAY_REQUIRED"
        )
    return await service.fund_escrow(
        escrow_id=escrow_id,
        payload=payload,
        actor=actor,
        idempotency_key=idempotency_key,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/escrows/{escrow_id}/checkout", summary="Create a Razorpay order for an escrow (OWNER)")
async def create_escrow_checkout(
    escrow_id: uuid.UUID,
    request: Request,
    actor: AuthenticatedUser = Depends(require_owner_or_admin),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    return await _service(request, session).create_escrow_checkout(escrow_id=escrow_id, actor=actor)


@router.post(
    "/escrows/{escrow_id}/checkout/verify",
    response_model=EscrowPaymentResponse,
    summary="Verify Razorpay Checkout payment and fund the escrow (OWNER)",
)
async def verify_escrow_checkout(
    escrow_id: uuid.UUID,
    payload: MilestoneVerifyRequest,
    request: Request,
    actor: AuthenticatedUser = Depends(require_owner_or_admin),
    session: AsyncSession = Depends(get_db_session),
) -> EscrowPaymentResponse:
    return await _service(request, session).verify_escrow_checkout(
        escrow_id=escrow_id,
        razorpay_order_id=payload.razorpay_order_id,
        razorpay_payment_id=payload.razorpay_payment_id,
        razorpay_signature=payload.razorpay_signature,
        actor=actor,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/escrows/{escrow_id}/hold", response_model=EscrowPaymentResponse)
async def hold_escrow(
    escrow_id: uuid.UUID,
    payload: EscrowActionRequest,
    request: Request,
    actor: AuthenticatedUser = Depends(require_owner_or_admin),
    session: AsyncSession = Depends(get_db_session),
) -> EscrowPaymentResponse:
    return await _service(request, session).hold_escrow(
        escrow_id=escrow_id,
        payload=payload,
        actor=actor,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/escrows/{escrow_id}/release", response_model=EscrowPaymentResponse)
async def release_escrow(
    escrow_id: uuid.UUID,
    payload: EscrowActionRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: AuthenticatedUser = Depends(require_owner_or_admin),
    session: AsyncSession = Depends(get_db_session),
) -> EscrowPaymentResponse:
    return await _service(request, session).release_escrow(
        escrow_id=escrow_id,
        payload=payload,
        actor=actor,
        idempotency_key=idempotency_key,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/escrows/{escrow_id}/refund", response_model=EscrowPaymentResponse)
async def refund_escrow(
    escrow_id: uuid.UUID,
    payload: RefundEscrowRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: AuthenticatedUser = Depends(require_owner_or_admin),
    session: AsyncSession = Depends(get_db_session),
) -> EscrowPaymentResponse:
    return await _service(request, session).refund_escrow(
        escrow_id=escrow_id,
        payload=payload,
        actor=actor,
        idempotency_key=idempotency_key,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/escrows/{escrow_id}/cancel", response_model=EscrowPaymentResponse)
async def cancel_escrow(
    escrow_id: uuid.UUID,
    payload: EscrowActionRequest,
    request: Request,
    actor: AuthenticatedUser = Depends(require_owner_or_admin),
    session: AsyncSession = Depends(get_db_session),
) -> EscrowPaymentResponse:
    return await _service(request, session).cancel_escrow(
        escrow_id=escrow_id,
        payload=payload,
        actor=actor,
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/projects/{project_id}", response_model=EscrowListResponse)
async def list_project_escrows(
    project_id: uuid.UUID,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> EscrowListResponse:
    return await _service(request, session).list_project_escrows(
        project_id=project_id,
        user=user,
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/escrows/{escrow_id}", response_model=EscrowPaymentResponse)
async def get_escrow(
    escrow_id: uuid.UUID,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> EscrowPaymentResponse:
    return await _service(request, session).get_escrow(
        escrow_id=escrow_id,
        user=user,
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/escrows/{escrow_id}/transactions", response_model=list[EscrowTransactionResponse])
async def get_escrow_transactions(
    escrow_id: uuid.UUID,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> list[EscrowTransactionResponse]:
    return await _service(request, session).get_escrow_transactions(
        escrow_id=escrow_id,
        user=user,
        request_id=getattr(request.state, "request_id", None),
    )


@router.get("/escrow/{task_id}", summary="Get task escrow payment status")
@router.get("/payments/escrow/{task_id}", summary="Get task escrow payment status alias")
async def get_task_escrow_status(
    task_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    """Escrow state for a task (= project) as shown in the freelancer workspace.

    Returns ``{"status": "none"}`` when the owner has not created an escrow yet.
    """
    try:
        project_id = uuid.UUID(task_id)
    except ValueError as exc:
        raise ValidationError("task_id must be a valid project UUID.", error_code="INVALID_TASK_ID") from exc

    listing = await _service(request, session).list_project_escrows(
        project_id=project_id,
        user=user,
        request_id=getattr(request.state, "request_id", None),
    )
    active = [item for item in listing.items if item.status not in {"CANCELLED"}]
    if not active:
        return {"status": "none", "reward": None, "amount": None, "currency": None, "escrowId": None}

    escrow = max(active, key=lambda item: item.created_at)
    return {
        "status": escrow.status.lower(),
        "escrowId": str(escrow.id),
        "reward": float(escrow.amount),
        "amount": float(escrow.amount),
        "currency": escrow.currency,
        "fundedAt": escrow.funded_at.isoformat() if escrow.funded_at else None,
        "heldAt": escrow.held_at.isoformat() if escrow.held_at else None,
        "releasedAt": escrow.released_at.isoformat() if escrow.released_at else None,
    }


@router.post(
    "/orders",
    response_model=MilestoneOrderResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a funded milestone order via Razorpay Route",
)
@router.post(
    "/milestones/orders",
    response_model=MilestoneOrderResponse,
    status_code=status.HTTP_201_CREATED,
    include_in_schema=False,
)
async def create_milestone_order(
    payload: MilestoneOrderCreateRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> MilestoneOrderResponse:
    """Create a funded milestone order via Razorpay Route with transfers on-hold."""
    return await _service(request, session).create_milestone_order(
        payload=payload,
        user=user,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post(
    "/verify",
    response_model=MilestoneVerifyResponse,
    status_code=status.HTTP_200_OK,
    summary="Verify HMAC-SHA256 signature from Razorpay modal and lock in escrow",
)
@router.post(
    "/milestones/verify",
    response_model=MilestoneVerifyResponse,
    status_code=status.HTTP_200_OK,
    include_in_schema=False,
)
async def verify_milestone_payment(
    payload: MilestoneVerifyRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> MilestoneVerifyResponse:
    """Verify HMAC signature from Razorpay checkout modal and lock funds in RBI Nodal Escrow."""
    return await _service(request, session).verify_milestone_payment(
        payload=payload,
        user=user,
        request_id=getattr(request.state, "request_id", None),
    )


@router.patch(
    "/transfers/{identifier}/release",
    response_model=MilestoneReleaseResponse,
    status_code=status.HTTP_200_OK,
    summary="Lift nodal hold on Razorpay Route transfer and trigger instant IMPS/UPI payout",
)
@router.post(
    "/settle",
    response_model=MilestoneReleaseResponse,
    status_code=status.HTTP_200_OK,
    summary="Settle milestone escrow payout alias",
    include_in_schema=False,
)
async def release_milestone_transfer(
    identifier: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> MilestoneReleaseResponse:
    """Lift nodal hold on Razorpay Route transfer, deduct Section 194-O TDS if applicable, and credit developer instantly."""
    return await _service(request, session).release_milestone_payout(
        identifier=identifier,
        user=user,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post(
    "/transfers/{identifier}/refund",
    response_model=MilestoneRefundResponse,
    status_code=status.HTTP_200_OK,
    summary="Reverse held milestone funds back to client's original UPI/card source",
)
async def refund_milestone_transfer(
    identifier: str,
    payload: MilestoneRefundRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> MilestoneRefundResponse:
    """Reverse held funds back to client's original UPI/card source."""
    return await _service(request, session).refund_milestone_escrow(
        identifier=identifier,
        payload=payload,
        user=user,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post(
    "/webhook",
    response_model=WebhookResponse,
    status_code=status.HTTP_200_OK,
    summary="Ingest and reconcile Razorpay webhooks (payment.captured, transfer.processed, etc.)",
)
async def razorpay_webhook(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> WebhookResponse:
    """Ingest Razorpay webhooks, verify cryptographic HMAC signature, and reconcile escrow states."""
    sig = request.headers.get("X-Razorpay-Signature", "")
    raw_body = await request.body()
    return await _service(request, session).process_razorpay_webhook(
        raw_body=raw_body,
        signature=sig,
        request_id=getattr(request.state, "request_id", None),
    )


@router.get(
    "/developers/{developer_id}/tds",
    response_model=DeveloperTdsSummaryResponse,
    status_code=status.HTTP_200_OK,
    summary="Get cumulative Section 194-O TDS standing for a developer",
)
async def get_developer_tds(
    developer_id: uuid.UUID,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> DeveloperTdsSummaryResponse:
    """Inspect cumulative annual Section 194-O TDS compliance and deductions."""
    if user.role != "ADMIN" and user.id != developer_id:
        # A paying owner may inspect TDS for a developer they actually have payouts with.
        has_relationship = False
        if user.role == "OWNER":
            has_relationship = (
                await session.execute(
                    select(EscrowMilestone.id)
                    .where(
                        EscrowMilestone.owner_id == user.id,
                        EscrowMilestone.developer_id == developer_id,
                    )
                    .limit(1)
                )
            ).first() is not None
        if not has_relationship:
            raise ForbiddenError("You may only view TDS for yourself or developers you have paid.")
    return await _service(request, session).get_developer_tds_summary(
        developer_id=developer_id,
    )


@router.post(
    "/transfers/{identifier}/auto-release",
    response_model=AutoReleaseExecutionResponse,
    status_code=status.HTTP_200_OK,
    summary="Trigger AI-guarded 5-day auto-release for an escrow milestone",
)
async def auto_release_milestone_transfer(
    identifier: str,
    payload: AutoReleaseExecutionRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_db_session),
) -> AutoReleaseExecutionResponse:
    """Evaluate and trigger AI-guarded auto-release when client is unresponsive."""
    return await _service(request, session).execute_ai_guarded_auto_release(
        identifier=identifier,
        payload=payload,
        actor=user,
        request_id=getattr(request.state, "request_id", None),
    )




