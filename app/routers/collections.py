"""Cycle tracking and collection actions: mark-paid, VPA auto-match, UPI intent links, winner payout."""
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auction_schemas import CycleDetail, CycleStatus, InstallmentFilter, InstallmentStatus, PayoutStatus
from app.auction_service import build_cycle_detail, display_name, load_state
from app.chit_service import get_group_or_404, require_access, require_owner
from app.collection_schemas import (
    MarkPaidRequest,
    MarkPaidResponse,
    MatchedTxn,
    MatchVpaRequest,
    MatchVpaResponse,
    PaymentMode,
    PayoutRequest,
    PayoutResponse,
    UnmatchedReason,
    UnmatchedTxn,
    UpiIntentResponse,
    UpiPurpose,
)
from app.database import get_db
from app.deps import get_current_user
from app.models import ChittiGroup, ChittiTicket, CycleInstallment, MonthlyCycle, User
from app.schemas import MAX_VPAS

router = APIRouter(tags=["collections"])

# Modes the organizer may undo by hand. UPI_AUTO (bank match) and SELF_ORGANIZER
# (organizer's own tickets) are system-set and stay locked.
_MANUAL_MODES = {"CASH", "UPI_MANUAL"}


# ---------- helpers ----------

async def _get_cycle(
    db: AsyncSession, group: ChittiGroup, cycle_number: int, is_extra: bool, *, for_update: bool = False
) -> MonthlyCycle:
    stmt = select(MonthlyCycle).where(
        MonthlyCycle.group_id == group.id,
        MonthlyCycle.cycle_number == cycle_number,
        MonthlyCycle.is_extra_auction.is_(is_extra),
    )
    if for_update:
        stmt = stmt.with_for_update()
    cycle = (await db.execute(stmt)).scalar_one_or_none()
    if cycle is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Cycle not found")
    return cycle


async def _refresh_cycle_status(db: AsyncSession, cycle: MonthlyCycle) -> None:
    """COMPLETED once every installment is paid and the winner payout is recorded."""
    await db.flush()
    pending = await db.scalar(
        select(func.count()).where(
            CycleInstallment.cycle_id == cycle.id, CycleInstallment.status != InstallmentStatus.PAID
        )
    )
    done = pending == 0 and cycle.payout_status == PayoutStatus.PAID
    cycle.status = CycleStatus.COMPLETED if done else CycleStatus.COLLECTING


def _utr_root(utr_col):
    # A combined payment covering K tickets is stored as UTR, UTR/2 .. UTR/K
    # (the column is unique), so duplicate checks compare the part before '/'.
    return func.split_part(utr_col, "/", 1)


async def _utrs_already_used(db: AsyncSession, utrs: list[str]) -> set[str]:
    if not utrs:
        return set()
    rows = await db.execute(
        select(_utr_root(CycleInstallment.utr_reference)).where(
            CycleInstallment.utr_reference.is_not(None),
            or_(CycleInstallment.utr_reference.in_(utrs), _utr_root(CycleInstallment.utr_reference).in_(utrs)),
        )
    )
    return set(rows.scalars().all())


async def _learn_vpa(db: AsyncSession, user_id: uuid.UUID, vpa: str) -> bool:
    """Atomically append a UPI ID to users.vpas if absent (case-insensitive) and below the limit."""
    res = await db.execute(
        text(
            "UPDATE users SET vpas = array_append(vpas, :vpa), updated_at = now() "
            "WHERE id = :uid "
            "AND NOT (:vpa = ANY(SELECT lower(v) FROM unnest(vpas) v)) "
            "AND cardinality(vpas) < :max"
        ),
        {"vpa": vpa, "uid": user_id, "max": MAX_VPAS},
    )
    return res.rowcount == 1


def _note_prefix(group_name: str) -> str:
    name = re.sub(r"(?i)\bchit(ti)?\b", "", group_name)
    return re.sub(r"[^A-Za-z0-9]", "", name)[:20] or "Chit"


def _upi_uri(vpa: str, name: str, amount: Decimal, note: str) -> tuple[str, str]:
    amt = f"{amount:.2f}"
    params = {"pa": vpa, "pn": name, "am": amt, "cu": "INR", "tn": note}
    return amt, "upi://pay?" + "&".join(f"{k}={quote(v, safe='')}" for k, v in params.items())


# ---------- cycle detail ----------

@router.get("/chits/{group_id}/cycles/{cycle_number}", response_model=CycleDetail)
async def get_cycle(
    group_id: uuid.UUID,
    cycle_number: int,
    status_filter: InstallmentFilter = Query(InstallmentFilter.all, alias="status"),
    is_extra_auction: bool = False,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CycleDetail:
    """Track one cycle: winner payout status, collection progress and per-ticket installments."""
    group = await get_group_or_404(db, group_id)
    await require_access(db, group, user)
    cycle = await _get_cycle(db, group, cycle_number, is_extra_auction)
    return await build_cycle_detail(db, await load_state(db, group), cycle, status_filter)


# ---------- mark paid / unpaid ----------

@router.post("/installments/{installment_id}/mark-paid", response_model=MarkPaidResponse)
async def mark_installment_paid(
    installment_id: uuid.UUID,
    body: MarkPaidRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MarkPaidResponse:
    """Organizer records cash / manual UPI; a member may self-report a UPI payment with its UTR."""
    inst = await db.get(CycleInstallment, installment_id, with_for_update=True)
    if inst is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Installment not found")
    group = await get_group_or_404(db, inst.group_id)
    if group.owner_id != user.id:
        if inst.user_id != user.id:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only report payments for your own dues")
        if body.payment_mode != PaymentMode.UPI_MANUAL:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Members can only report UPI payments")
        if not body.utr_reference:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "utr_reference is required to report a UPI payment")

    if inst.status == InstallmentStatus.PAID:
        raise HTTPException(status.HTTP_409_CONFLICT, "This installment is already paid")
    if body.utr_reference and await _utrs_already_used(db, [body.utr_reference]):
        raise HTTPException(status.HTTP_409_CONFLICT, "This UTR is already recorded against another payment")

    inst.status = InstallmentStatus.PAID
    inst.payment_mode = body.payment_mode.value
    inst.paid_via_vpa = body.paid_via_vpa
    inst.utr_reference = body.utr_reference
    inst.paid_at = body.paid_at or datetime.now(timezone.utc)
    learned = await _learn_vpa(db, inst.user_id, body.paid_via_vpa) if body.learn_vpa else False

    cycle = await db.get(MonthlyCycle, inst.cycle_id, with_for_update=True)
    try:
        await _refresh_cycle_status(db, cycle)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "This UTR is already recorded against another payment")
    return MarkPaidResponse(
        installment_id=inst.id, status=inst.status, payment_mode=inst.payment_mode,
        paid_via_vpa=inst.paid_via_vpa, utr_reference=inst.utr_reference, paid_at=inst.paid_at,
        vpa_learned=learned, cycle_status=cycle.status,
    )


@router.post("/installments/{installment_id}/mark-unpaid", response_model=CycleDetail)
async def mark_installment_unpaid(
    installment_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CycleDetail:
    """Organizer undoes a manual payment entry (e.g. marked by mistake)."""
    inst = await db.get(CycleInstallment, installment_id, with_for_update=True)
    if inst is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Installment not found")
    group = await get_group_or_404(db, inst.group_id)
    require_owner(group, user)
    if inst.status != InstallmentStatus.PAID:
        raise HTTPException(status.HTTP_409_CONFLICT, "This due is not marked as paid")
    if inst.payment_mode not in _MANUAL_MODES:
        raise HTTPException(status.HTTP_409_CONFLICT, "This payment was recorded automatically and can't be undone")
    inst.status = InstallmentStatus.PENDING
    inst.payment_mode = inst.utr_reference = inst.paid_via_vpa = None
    inst.paid_at = None
    cycle = await db.get(MonthlyCycle, inst.cycle_id, with_for_update=True)
    await _refresh_cycle_status(db, cycle)
    await db.commit()
    return await build_cycle_detail(db, await load_state(db, group), cycle)


# ---------- VPA auto-match ----------

@router.post("/chits/{group_id}/cycles/{cycle_number}/match-vpa", response_model=MatchVpaResponse)
async def match_vpa(
    group_id: uuid.UUID,
    cycle_number: int,
    body: MatchVpaRequest,
    is_extra_auction: bool = False,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MatchVpaResponse:
    """Match incoming UPI credits to members' registered VPAs and mark those dues PAID (UPI_AUTO)."""
    group = await get_group_or_404(db, group_id)
    require_owner(group, user)
    cycle = await _get_cycle(db, group, cycle_number, is_extra_auction, for_update=True)

    rows = (
        await db.execute(
            select(CycleInstallment, ChittiTicket, User)
            .join(ChittiTicket, ChittiTicket.id == CycleInstallment.ticket_id)
            .join(User, User.id == CycleInstallment.user_id)
            .where(CycleInstallment.cycle_id == cycle.id, CycleInstallment.status != InstallmentStatus.PAID)
            .order_by(ChittiTicket.ticket_number)
            .with_for_update(of=CycleInstallment)
        )
    ).all()
    open_by_user: dict[uuid.UUID, list[tuple[CycleInstallment, ChittiTicket, User]]] = {}
    vpa_owners: dict[str, set[uuid.UUID]] = {}
    for inst, t, u in rows:
        open_by_user.setdefault(u.id, []).append((inst, t, u))
        for v in u.vpas or []:
            vpa_owners.setdefault(v.lower(), set()).add(u.id)

    used = await _utrs_already_used(db, [tx.utr_reference for tx in body.transactions])
    now = datetime.now(timezone.utc)
    matched: list[MatchedTxn] = []
    unmatched: list[UnmatchedTxn] = []

    def miss(tx, reason: UnmatchedReason) -> None:
        unmatched.append(UnmatchedTxn(
            utr_reference=tx.utr_reference, payer_vpa=tx.payer_vpa, amount=tx.amount, reason=reason,
        ))

    for tx in body.transactions:
        if tx.utr_reference in used:
            miss(tx, UnmatchedReason.DUPLICATE_UTR)
            continue
        owners = {uid for uid in vpa_owners.get(tx.payer_vpa, set()) if open_by_user.get(uid)}
        if not owners:
            miss(tx, UnmatchedReason.VPA_NOT_LINKED_TO_PENDING_MEMBER)
            continue
        if len(owners) > 1:
            miss(tx, UnmatchedReason.VPA_LINKED_TO_MULTIPLE_MEMBERS)
            continue
        open_items = open_by_user[owners.pop()]
        due = open_items[0][0].net_payable
        k, rem = divmod(tx.amount, due) if due > 0 else (0, 1)
        if rem != 0 or not 1 <= k <= len(open_items):
            miss(tx, UnmatchedReason.AMOUNT_MISMATCH)
            continue
        covered, open_items[:] = open_items[: int(k)], open_items[int(k):]
        for n, (inst, _, _) in enumerate(covered, start=1):
            inst.status = InstallmentStatus.PAID
            inst.payment_mode = "UPI_AUTO"
            inst.paid_via_vpa = tx.payer_vpa
            inst.utr_reference = tx.utr_reference if n == 1 else f"{tx.utr_reference}/{n}"
            inst.paid_at = tx.paid_at or now
        used.add(tx.utr_reference)
        t0, u0 = covered[0][1], covered[0][2]
        matched.append(MatchedTxn(
            utr_reference=tx.utr_reference, payer_vpa=tx.payer_vpa, ticket_number=t0.ticket_number,
            ticket_numbers=[t.ticket_number for _, t, _ in covered], member_name=display_name(t0, u0),
            amount=tx.amount,
        ))

    try:
        await _refresh_cycle_status(db, cycle)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "A UTR in this batch was recorded concurrently; retry")
    return MatchVpaResponse(
        matched_count=len(matched), unmatched_count=len(unmatched), matched=matched, unmatched=unmatched,
        cycle_status=cycle.status,
    )


# ---------- UPI intent ----------

@router.get("/chits/{group_id}/cycles/{cycle_number}/upi-intent", response_model=UpiIntentResponse)
async def upi_intent(
    group_id: uuid.UUID,
    cycle_number: int,
    purpose: UpiPurpose = UpiPurpose.MEMBER_PAY,
    ticket_id: uuid.UUID | None = None,
    is_extra_auction: bool = False,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UpiIntentResponse:
    """Build a upi://pay link: member -> organizer for a due, or organizer -> winner for the payout."""
    group = await get_group_or_404(db, group_id)
    await require_access(db, group, user)
    cycle = await _get_cycle(db, group, cycle_number, is_extra_auction)
    prefix = f"{_note_prefix(group.name)}-{'X' if cycle.is_extra_auction else 'M'}{cycle.cycle_number}"

    if purpose == UpiPurpose.WINNER_PAYOUT:
        require_owner(group, user)
        if cycle.payout_status == PayoutStatus.PAID:
            raise HTTPException(status.HTTP_409_CONFLICT, "Winner payout is already recorded")
        t = await db.get(ChittiTicket, cycle.winning_ticket_id)
        winner = await db.get(User, t.user_id)
        if not winner.vpas:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "The winner has no UPI ID set")
        name, vpa, amount = display_name(t, winner), winner.vpas[0], cycle.winner_payout_amount
        note = f"{prefix}-PAYOUT"
    else:
        stmt = (
            select(CycleInstallment, ChittiTicket)
            .join(ChittiTicket, ChittiTicket.id == CycleInstallment.ticket_id)
            .where(CycleInstallment.cycle_id == cycle.id)
        )
        if ticket_id:
            row = (await db.execute(stmt.where(CycleInstallment.ticket_id == ticket_id))).first()
            if row is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "No installment for this ticket in this cycle")
            if row[0].user_id != user.id and group.owner_id != user.id:
                raise HTTPException(status.HTTP_403_FORBIDDEN, "This ticket is not yours")
            if row[0].status == InstallmentStatus.PAID:
                raise HTTPException(status.HTTP_409_CONFLICT, "This installment is already paid")
        else:
            mine = (
                await db.execute(stmt.where(
                    CycleInstallment.user_id == user.id, CycleInstallment.status != InstallmentStatus.PAID
                ))
            ).all()
            if not mine:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "You have no pending due in this cycle")
            if len(mine) > 1:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST, "You hold multiple open tickets in this cycle; pass ticket_id"
                )
            row = mine[0]
        inst, t = row
        owner = await db.get(User, group.owner_id)
        if not owner.vpas:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "The organizer has no UPI ID set")
        name, vpa, amount = owner.name or owner.phone, owner.vpas[0], inst.net_payable
        note = f"{prefix}-T{t.ticket_number:02d}"

    amt, uri = _upi_uri(vpa, name, amount, note)
    return UpiIntentResponse(
        purpose=purpose, payee_name=name, payee_vpa=vpa, amount=amt, transaction_note=note, upi_uri=uri,
    )


# ---------- winner payout ----------

@router.post("/chits/{group_id}/cycles/{cycle_number}/payout", response_model=PayoutResponse)
async def record_payout(
    group_id: uuid.UUID,
    cycle_number: int,
    body: PayoutRequest,
    is_extra_auction: bool = False,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PayoutResponse:
    """Organizer records the winner's disbursement UTR; the cycle completes once all dues are in."""
    group = await get_group_or_404(db, group_id)
    require_owner(group, user)
    cycle = await _get_cycle(db, group, cycle_number, is_extra_auction, for_update=True)
    if cycle.payout_status == PayoutStatus.PAID:
        raise HTTPException(status.HTTP_409_CONFLICT, "Winner payout is already recorded")
    dup = await db.scalar(select(func.count()).where(MonthlyCycle.payout_utr == body.payout_utr))
    if dup:
        raise HTTPException(status.HTTP_409_CONFLICT, "This UTR is already recorded against another payout")
    cycle.payout_status = PayoutStatus.PAID
    cycle.payout_utr = body.payout_utr
    cycle.payout_paid_at = datetime.now(timezone.utc)
    await _refresh_cycle_status(db, cycle)
    await db.commit()
    t = await db.get(ChittiTicket, cycle.winning_ticket_id)
    winner = await db.get(User, t.user_id)
    return PayoutResponse(
        cycle_id=cycle.id, cycle_number=cycle.cycle_number, is_extra_auction=cycle.is_extra_auction,
        winner_name=display_name(t, winner), winner_payout_amount=cycle.winner_payout_amount,
        payout_status=cycle.payout_status, payout_utr=cycle.payout_utr, payout_paid_at=cycle.payout_paid_at,
        cycle_status=cycle.status,
    )
