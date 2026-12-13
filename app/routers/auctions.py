import uuid
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy import select

from app.auction_schemas import (
    AuctionRequest,
    AuctionSettlementPreview,
    AuctionTracker,
    CycleDetail,
    EditAuctionRequest,
    NextAuction,
    UnwonTicket,
)
from app.auction_service import (
    apply_settlement,
    build_cycle_detail,
    display_name,
    edit_blocked_reason,
    list_cycle_summaries,
    revert_cycle,
    load_state,
    scheduled_auction_date,
    settle,
    to_preview,
)
from app.chit_schemas import ChitStatus, ChitType
from app.chit_service import get_group_or_404, require_access, require_owner
from app.database import get_db
from app.deps import get_current_user
from app.models import CycleInstallment, MonthlyCycle, User

router = APIRouter(prefix="/chits/{group_id}/auctions", tags=["auctions"])


@router.post("/preview", response_model=AuctionSettlementPreview)
async def preview_auction(
    group_id: uuid.UUID,
    body: AuctionRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AuctionSettlementPreview:
    """Dry-run: validates the auction and returns the settlement math without saving anything."""
    group = await get_group_or_404(db, group_id)
    require_owner(group, user)
    return to_preview(settle(await load_state(db, group), body))


@router.post("", response_model=CycleDetail, status_code=status.HTTP_201_CREATED)
async def confirm_auction(
    group_id: uuid.UUID,
    body: AuctionRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CycleDetail:
    """Record the auction result, update the surplus pool and generate this cycle's dues."""
    group = await get_group_or_404(db, group_id, for_update=True)
    require_owner(group, user)
    state = await load_state(db, group)
    settlement = settle(state, body)
    try:
        cycle = await apply_settlement(db, state, settlement)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "This auction was already recorded")
    await db.refresh(group)
    return await build_cycle_detail(db, await load_state(db, group), cycle)


async def _revert_for_edit(db: AsyncSession, group_id: uuid.UUID, cycle_id: uuid.UUID, user: User, body: EditAuctionRequest):
    """Lock the group, check the edit is allowed, undo the auction and re-settle it (not committed)."""
    group = await get_group_or_404(db, group_id, for_update=True)
    require_owner(group, user)
    cycle = await db.get(MonthlyCycle, cycle_id)
    if cycle is None or cycle.group_id != group.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Auction not found")
    state = await load_state(db, group)
    insts = (await db.execute(select(CycleInstallment).where(CycleInstallment.cycle_id == cycle.id))).scalars().all()
    reason = edit_blocked_reason(state, cycle, list(insts))
    if reason:
        raise HTTPException(status.HTTP_409_CONFLICT, reason)

    created_at = cycle.created_at
    req = AuctionRequest(
        cycle_number=cycle.cycle_number, is_extra_auction=cycle.is_extra_auction,
        winning_ticket_id=body.winning_ticket_id, winning_bid_amount=body.winning_bid_amount,
        auction_date=body.auction_date or cycle.auction_date, due_date=body.due_date,
    )
    await revert_cycle(db, state, cycle)
    state = await load_state(db, group)
    return group, state, settle(state, req), created_at


@router.post("/{cycle_id}/preview", response_model=AuctionSettlementPreview)
async def preview_auction_edit(
    group_id: uuid.UUID,
    cycle_id: uuid.UUID,
    body: EditAuctionRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AuctionSettlementPreview:
    """Dry-run of an edit: settlement math as if the auction were re-recorded. Nothing is saved."""
    try:
        _, _, settlement, _ = await _revert_for_edit(db, group_id, cycle_id, user, body)
        return to_preview(settlement)
    finally:
        await db.rollback()


@router.put("/{cycle_id}", response_model=CycleDetail)
async def edit_auction(
    group_id: uuid.UUID,
    cycle_id: uuid.UUID,
    body: EditAuctionRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CycleDetail:
    """Correct the latest auction within the edit window, before any member payment or winner payout.

    Dues are regenerated; the edit window still counts from the original recording.
    """
    group, state, settlement, created_at = await _revert_for_edit(db, group_id, cycle_id, user, body)
    cycle = await apply_settlement(db, state, settlement)
    cycle.created_at = created_at
    await db.commit()
    await db.refresh(group)
    return await build_cycle_detail(db, await load_state(db, group), cycle)


@router.get("", response_model=AuctionTracker)
async def auction_tracker(
    group_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AuctionTracker:
    """All auctions held so far with collection progress, plus what's next."""
    group = await get_group_or_404(db, group_id)
    await require_access(db, group, user)
    state = await load_state(db, group)
    cycles = await list_cycle_summaries(db, state)

    next_auction = None
    n = state.next_regular_cycle()
    if group.status == ChitStatus.ACTIVE and n is not None:
        if state.is_fcf_first(n):
            eligible = [r for r in state.tickets.values() if r[0].is_owner_first_chit]
        else:
            eligible = [state.tickets[tid] for tid in state.unwon_ids if state.tickets[tid][0].status == "ACTIVE"]
        eligible.sort(key=lambda r: r[0].ticket_number)
        is_final = not state.is_fcf_first(n) and len(state.unwon_ids) == 1
        next_auction = NextAuction(
            cycle_number=n,
            scheduled_date=scheduled_auction_date(group, n),
            is_final_ticket=is_final,
            min_bid_amount=Decimal("0.00") if is_final or state.is_fcf_first(n) else group.min_auction_amount,
            eligible_tickets=[UnwonTicket(ticket_id=t.id, ticket_number=t.ticket_number, display_name=display_name(t, u)) for t, u in eligible],
        )

    can_extra = (
        group.status == ChitStatus.ACTIVE
        and group.chit_type == ChitType.EXTRA_AUCTION
        and state.last_regular > 0
        and state.last_regular not in state.extra_numbers
        and len(state.unwon_ids) >= 1
        and group.surplus_pool_balance >= state.min_extra_pool_required()
    )
    regular_done = len(state.regular_numbers)
    return AuctionTracker(
        group_id=group.id,
        group_status=group.status,
        chit_type=group.chit_type,
        total_months=group.total_months,
        months_reduced=group.months_reduced,
        effective_months=state.effective_months,
        completed_auctions=len(cycles),
        remaining_auctions=max(state.effective_months - regular_done, 0),
        surplus_pool_balance=group.surplus_pool_balance,
        total_payout_disbursed=sum((c.winner_payout_amount for c in cycles if c.payout_status == "PAID"), Decimal("0.00")),
        total_commission_earned=sum((c.commission_amount for c in cycles), Decimal("0.00")),
        next_auction=next_auction,
        can_trigger_extra_auction=can_extra,
        cycles=cycles,
    )
