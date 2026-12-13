"""Auction settlement math, cycle scheduling and cycle/installment read models."""
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auction_schemas import (
    AuctionRequest,
    AuctionSettlementPreview,
    CollectionProgress,
    CycleDetail,
    CycleStatus,
    CycleSummary,
    InstallmentFilter,
    InstallmentOut,
    InstallmentStatus,
    PayoutStatus,
    WinnerOut,
)
from app.chit_schemas import ChitStatus, ChitType, CommissionMode
from app.chit_service import commission_per_month
from app.config import get_settings
from app.models import ChittiGroup, ChittiTicket, CycleInstallment, MonthlyCycle, User

ZERO = Decimal("0.00")
CENTS = Decimal("0.01")
RUPEE = Decimal("1")


def floor_rupee(x: Decimal) -> Decimal:
    return x.quantize(RUPEE, rounding=ROUND_FLOOR).quantize(CENTS)


def ceil_rupee(x: Decimal) -> Decimal:
    return x.quantize(RUPEE, rounding=ROUND_CEILING).quantize(CENTS)


def display_name(t: ChittiTicket, u: User) -> str:
    return u.name or t.member_alias or u.phone


def winner_out(t: ChittiTicket, u: User) -> WinnerOut:
    return WinnerOut(
        ticket_id=t.id, ticket_number=t.ticket_number, user_id=u.id, phone=u.phone,
        display_name=display_name(t, u), primary_vpa=u.vpas[0] if u.vpas else None,
    )


# ---------- schedule ----------

def _shift_month(year: int, month: int, n: int) -> tuple[int, int]:
    idx = year * 12 + (month - 1) + n
    return idx // 12, idx % 12 + 1


def scheduled_auction_date(g: ChittiGroup, cycle_number: int) -> date:
    """Auction for cycle N falls on auction_day, N-1 months after the first auction on/after start_date."""
    s = g.start_date
    offset = 0 if date(s.year, s.month, g.auction_day) >= s else 1
    y, m = _shift_month(s.year, s.month, offset + cycle_number - 1)
    return date(y, m, g.auction_day)


def default_due_date(g: ChittiGroup, auction_date: date) -> date:
    d = date(auction_date.year, auction_date.month, g.payment_due_day)
    if d < auction_date:
        y, m = _shift_month(d.year, d.month, 1)
        d = date(y, m, g.payment_due_day)
    return d


# ---------- state ----------

@dataclass
class AuctionState:
    group: ChittiGroup
    tickets: dict[uuid.UUID, tuple[ChittiTicket, User]]
    regular_numbers: set[int] = field(default_factory=set)
    extra_numbers: set[int] = field(default_factory=set)

    @property
    def last_regular(self) -> int:
        return max(self.regular_numbers, default=0)

    @property
    def unwon_ids(self) -> set[uuid.UUID]:
        return {tid for tid, (t, _) in self.tickets.items() if not t.has_won_auction}

    @property
    def effective_months(self) -> int:
        return self.group.total_months - self.group.months_reduced

    def next_regular_cycle(self) -> int | None:
        n = self.last_regular + 1
        return n if n <= self.effective_months else None

    def is_fcf_first(self, cycle_number: int) -> bool:
        return self.group.commission_mode == CommissionMode.FIRST_CHIT_FREE and cycle_number == 1

    def min_extra_pool_required(self) -> Decimal:
        g = self.group
        return g.total_amount - g.min_auction_amount + commission_per_month(g)


async def load_state(db: AsyncSession, group: ChittiGroup) -> AuctionState:
    rows = (
        await db.execute(
            select(ChittiTicket, User).join(User, User.id == ChittiTicket.user_id)
            .where(ChittiTicket.group_id == group.id)
        )
    ).all()
    cycles = (
        await db.execute(
            select(MonthlyCycle.cycle_number, MonthlyCycle.is_extra_auction).where(MonthlyCycle.group_id == group.id)
        )
    ).all()
    return AuctionState(
        group=group,
        tickets={t.id: (t, u) for t, u in rows},
        regular_numbers={n for n, extra in cycles if not extra},
        extra_numbers={n for n, extra in cycles if extra},
    )


# ---------- settlement math ----------

@dataclass
class Settlement:
    req: AuctionRequest
    ticket: ChittiTicket
    winner_user: User
    is_fcf_first: bool
    is_final_ticket: bool
    commission: Decimal
    payout: Decimal
    net_surplus: Decimal
    dividend: Decimal
    extra_charge: Decimal
    base_per_ticket: Decimal
    net_payable: Decimal
    paying_tickets: int
    pool_before: Decimal
    pool_used: Decimal
    pool_after: Decimal
    months_reduced_after: int
    unwon_after: int
    can_trigger_extra: bool
    auction_date: date
    due_date: date


def _bad(msg: str, code: int = status.HTTP_400_BAD_REQUEST) -> HTTPException:
    return HTTPException(code, msg)


def settle(state: AuctionState, req: AuctionRequest) -> Settlement:
    """Validate an auction against the chit rules and compute its settlement. Pure: no DB writes."""
    g = state.group
    if g.status != ChitStatus.ACTIVE:
        raise _bad(f"Auctions can only run on an ACTIVE chit (this one is {g.status})")

    row = state.tickets.get(req.winning_ticket_id)
    if row is None:
        raise _bad("Winning ticket not found in this chit", status.HTTP_404_NOT_FOUND)
    t, u = row
    if t.status != "ACTIVE":
        raise _bad(f"Ticket #{t.ticket_number} is {t.status} and cannot win")

    n = req.cycle_number
    if req.is_extra_auction:
        if g.chit_type != ChitType.EXTRA_AUCTION:
            raise _bad("Extra auctions are only allowed for EXTRA_AUCTION chits")
        if state.last_regular == 0:
            raise _bad("Run the first regular auction before an extra auction")
        if n in state.extra_numbers:
            raise _bad(f"An extra auction already exists for cycle {n}", status.HTTP_409_CONFLICT)
        if n != state.last_regular:
            raise _bad(f"Extra auction must be attached to the latest cycle ({state.last_regular})")
    else:
        if n in state.regular_numbers:
            raise _bad(f"Auction for cycle {n} already exists", status.HTTP_409_CONFLICT)
        expected = state.last_regular + 1
        if expected > state.effective_months:
            raise _bad("All auctions for this chit are done")
        if n != expected:
            raise _bad(f"Next auction is cycle {expected}")

    fcf_first = not req.is_extra_auction and state.is_fcf_first(n)
    T, N, B = g.total_amount, g.total_months, g.base_monthly_amount
    bid = req.winning_bid_amount
    commission = commission_per_month(g)

    if fcf_first:
        if not t.is_owner_first_chit:
            raise _bad("Under FIRST_CHIT_FREE, cycle 1 goes to the organizer's Ticket #1")
        if bid != 0:
            raise _bad("Under FIRST_CHIT_FREE, the cycle 1 bid must be 0")
    elif t.has_won_auction:
        raise _bad(f"Ticket #{t.ticket_number} already won in month {t.won_in_month}")

    unwon = state.unwon_ids
    is_final = not fcf_first and unwon == {t.id}
    if bid >= T:
        raise _bad(f"winning_bid_amount must be less than total_amount ({T})")
    if not fcf_first and not is_final and bid < g.min_auction_amount:
        raise _bad(f"winning_bid_amount must be at least min_auction_amount ({g.min_auction_amount})")

    payout = T - bid
    pool = g.surplus_pool_balance
    dividend = extra = pool_used = net_surplus = ZERO

    if req.is_extra_auction:
        # Funded from the surplus pool; members pay nothing unless this is the final close-out.
        required = payout + commission
        pool_used = min(pool, required)
        shortfall = required - pool_used
        if shortfall > 0 and not is_final:
            raise _bad(f"Insufficient surplus pool: {pool} available, {required} required")
        if shortfall > 0:
            extra = ceil_rupee(shortfall / N)
        pool_after = pool - pool_used + (extra * N - shortfall)
        base = ZERO
        months_reduced_after = g.months_reduced + 1
    else:
        surplus = bid - commission
        if surplus >= 0:
            net_surplus = surplus
            if g.chit_type == ChitType.DIVIDEND_DISTRIBUTE:
                dividend = floor_rupee(surplus / N)
                pool_after = pool + surplus - dividend * N  # fractional remainder carries forward
            else:
                pool_after = pool + surplus  # EXTRA_AUCTION accumulates the whole surplus
        else:
            # Commission shortfall (typically the last unwon ticket bidding 0):
            # use the carried-forward pool first, charge the rest across all tickets.
            shortfall = -surplus
            pool_used = min(pool, shortfall)
            remaining = shortfall - pool_used
            if remaining > 0:
                extra = ceil_rupee(remaining / N)
            pool_after = pool - pool_used + (extra * N - remaining)
        base = B
        months_reduced_after = g.months_reduced

    net_payable = base - dividend + extra
    paying = sum(1 for tt, _ in state.tickets.values() if tt.status == "ACTIVE") if net_payable > 0 else 0
    unwon_after = len(unwon - {t.id})
    can_trigger = (
        g.chit_type == ChitType.EXTRA_AUCTION
        and not req.is_extra_auction
        and unwon_after >= 1
        and pool_after >= state.min_extra_pool_required()
    )

    auction_date = req.auction_date or (date.today() if req.is_extra_auction else scheduled_auction_date(g, n))
    due_date = req.due_date or default_due_date(g, auction_date)

    return Settlement(
        req=req, ticket=t, winner_user=u, is_fcf_first=fcf_first, is_final_ticket=is_final,
        commission=commission, payout=payout, net_surplus=net_surplus, dividend=dividend, extra_charge=extra,
        base_per_ticket=base, net_payable=net_payable, paying_tickets=paying,
        pool_before=pool, pool_used=pool_used, pool_after=pool_after,
        months_reduced_after=months_reduced_after, unwon_after=unwon_after, can_trigger_extra=can_trigger,
        auction_date=auction_date, due_date=due_date,
    )


def to_preview(s: Settlement) -> AuctionSettlementPreview:
    return AuctionSettlementPreview(
        cycle_number=s.req.cycle_number, is_extra_auction=s.req.is_extra_auction,
        winner=winner_out(s.ticket, s.winner_user), is_final_ticket=s.is_final_ticket,
        winning_bid_amount=s.req.winning_bid_amount, winner_payout_amount=s.payout,
        commission_amount=s.commission, net_surplus_amount=s.net_surplus, dividend_per_ticket=s.dividend,
        extra_charge_per_ticket=s.extra_charge, net_payable_per_ticket=s.net_payable,
        paying_tickets=s.paying_tickets, total_collection_expected=s.net_payable * s.paying_tickets,
        surplus_pool_used=s.pool_used, current_surplus_pool=s.pool_before, updated_surplus_pool=s.pool_after,
        months_reduced_after=s.months_reduced_after, can_trigger_extra_auction=s.can_trigger_extra,
        auction_date=s.auction_date, due_date=s.due_date,
    )


async def apply_settlement(db: AsyncSession, state: AuctionState, s: Settlement) -> MonthlyCycle:
    """Persist the auction: cycle row, winner flag, group pool, installments. Caller commits."""
    g = state.group
    now = datetime.now(timezone.utc)
    winner_is_owner = s.winner_user.id == g.owner_id

    cycle = MonthlyCycle(
        group_id=g.id, cycle_number=s.req.cycle_number, is_extra_auction=s.req.is_extra_auction,
        created_at=now,  # set explicitly: the edit window is measured from it
        winning_ticket_id=s.ticket.id, winning_bid_amount=s.req.winning_bid_amount,
        commission_amount=s.commission, net_surplus_amount=s.net_surplus,
        dividend_per_ticket=s.dividend, extra_charge_per_ticket=s.extra_charge,
        net_payable_per_ticket=s.net_payable, winner_payout_amount=s.payout,
        # Organizer winning their own ticket already holds the pool.
        payout_status=PayoutStatus.PAID if winner_is_owner else PayoutStatus.PENDING,
        payout_paid_at=now if winner_is_owner else None,
        auction_date=s.auction_date, due_date=s.due_date, status=CycleStatus.COLLECTING,
    )
    db.add(cycle)
    await db.flush()

    if not s.is_fcf_first:
        s.ticket.has_won_auction = True
        s.ticket.won_in_month = s.req.cycle_number

    g.surplus_pool_balance = s.pool_after
    g.months_reduced = s.months_reduced_after

    all_paid = True
    if s.net_payable > 0:
        for t, _ in sorted(state.tickets.values(), key=lambda r: r[0].ticket_number):
            if t.status != "ACTIVE":
                continue
            self_paid = t.user_id == g.owner_id
            all_paid &= self_paid
            db.add(CycleInstallment(
                cycle_id=cycle.id, group_id=g.id, ticket_id=t.id, user_id=t.user_id,
                base_amount=s.base_per_ticket, dividend_discount=s.dividend, extra_charge=s.extra_charge,
                net_payable=s.net_payable,
                status=InstallmentStatus.PAID if self_paid else InstallmentStatus.PENDING,
                payment_mode="SELF_ORGANIZER" if self_paid else None,
                paid_at=now if self_paid else None,
            ))

    if all_paid and cycle.payout_status == PayoutStatus.PAID:
        cycle.status = CycleStatus.COMPLETED
    if s.unwon_after == 0:
        g.status = ChitStatus.COMPLETED
    await db.flush()
    return cycle


# ---------- read models ----------

def effective_status(inst: CycleInstallment, due: date, today: date) -> InstallmentStatus:
    if inst.status == InstallmentStatus.PENDING and today > due:
        return InstallmentStatus.OVERDUE
    return InstallmentStatus(inst.status)


def progress_of(installments: list[CycleInstallment], due: date, today: date) -> CollectionProgress:
    statuses = [effective_status(i, due, today) for i in installments]
    expected = sum((i.net_payable for i in installments), ZERO)
    collected = sum((i.net_payable for i, st in zip(installments, statuses) if st == InstallmentStatus.PAID), ZERO)
    return CollectionProgress(
        total_count=len(installments),
        paid_count=statuses.count(InstallmentStatus.PAID),
        pending_count=statuses.count(InstallmentStatus.PENDING),
        overdue_count=statuses.count(InstallmentStatus.OVERDUE),
        total_expected_amount=expected,
        total_collected_amount=collected,
        total_pending_amount=expected - collected,
    )


# ---------- editing a recorded auction ----------

def edit_deadline(c: MonthlyCycle) -> datetime:
    return c.created_at + timedelta(hours=get_settings().AUCTION_EDIT_WINDOW_HOURS)


def edit_blocked_reason(
    state: AuctionState, c: MonthlyCycle, insts: list[CycleInstallment], now: datetime | None = None
) -> str | None:
    """Why this auction can no longer be edited, or None if it still can."""
    now = now or datetime.now(timezone.utc)
    if now > edit_deadline(c):
        return "The edit window for this auction has closed"
    later = (
        any(n > c.cycle_number for n in state.regular_numbers)
        or (not c.is_extra_auction and c.cycle_number in state.extra_numbers)
    )
    if later:
        return "Only the latest auction can be edited"
    if c.payout_status == PayoutStatus.PAID and state.tickets[c.winning_ticket_id][1].id != state.group.owner_id:
        return "The winner payout is already recorded"
    if any(i.status == InstallmentStatus.PAID and i.payment_mode != "SELF_ORGANIZER" for i in insts):
        return "Members have already paid for this auction"
    return None


async def revert_cycle(db: AsyncSession, state: AuctionState, c: MonthlyCycle) -> None:
    """Undo a recorded auction so it can be settled again. Caller re-settles and commits.

    The surplus pool before the auction is rebuilt from the cycle's stored figures
    (inverse of settle()):
      regular: pool_before = pool_after - (bid - commission) + (dividend - extra) * N
      extra:   pool_before = pool_after + (payout + commission) - extra * N
    """
    g = state.group
    N = g.total_months
    if c.is_extra_auction:
        g.surplus_pool_balance += c.winner_payout_amount + c.commission_amount - c.extra_charge_per_ticket * N
        g.months_reduced -= 1
    else:
        g.surplus_pool_balance += (
            -(c.winning_bid_amount - c.commission_amount) + (c.dividend_per_ticket - c.extra_charge_per_ticket) * N
        )

    t = state.tickets[c.winning_ticket_id][0]
    if not (not c.is_extra_auction and state.is_fcf_first(c.cycle_number)):
        t.has_won_auction = False
        t.won_in_month = None
    if g.status == ChitStatus.COMPLETED:
        g.status = ChitStatus.ACTIVE

    for i in (await db.execute(select(CycleInstallment).where(CycleInstallment.cycle_id == c.id))).scalars().all():
        await db.delete(i)
    await db.delete(c)
    await db.flush()


def _summary_fields(
    c: MonthlyCycle, winner: WinnerOut, progress: CollectionProgress, blocked: str | None
) -> dict:
    return dict(
        created_at=c.created_at, edit_deadline=edit_deadline(c), can_edit=blocked is None,
        edit_blocked_reason=blocked,
        id=c.id, cycle_number=c.cycle_number, is_extra_auction=c.is_extra_auction, status=c.status,
        auction_date=c.auction_date, due_date=c.due_date, winner=winner,
        winning_bid_amount=c.winning_bid_amount, winner_payout_amount=c.winner_payout_amount,
        commission_amount=c.commission_amount, dividend_per_ticket=c.dividend_per_ticket,
        extra_charge_per_ticket=c.extra_charge_per_ticket, net_payable_per_ticket=c.net_payable_per_ticket,
        payout_status=c.payout_status, payout_utr=c.payout_utr, payout_paid_at=c.payout_paid_at,
        progress=progress,
    )


async def list_cycle_summaries(db: AsyncSession, state: AuctionState) -> list[CycleSummary]:
    cycles = (
        await db.execute(
            select(MonthlyCycle).where(MonthlyCycle.group_id == state.group.id)
            .order_by(MonthlyCycle.cycle_number, MonthlyCycle.is_extra_auction)
        )
    ).scalars().all()
    if not cycles:
        return []
    insts = (
        await db.execute(select(CycleInstallment).where(CycleInstallment.cycle_id.in_([c.id for c in cycles])))
    ).scalars().all()
    by_cycle: dict[uuid.UUID, list[CycleInstallment]] = {}
    for i in insts:
        by_cycle.setdefault(i.cycle_id, []).append(i)
    today = date.today()
    return [
        CycleSummary(**_summary_fields(
            c, winner_out(*state.tickets[c.winning_ticket_id]), progress_of(by_cycle.get(c.id, []), c.due_date, today),
            edit_blocked_reason(state, c, by_cycle.get(c.id, [])),
        ))
        for c in cycles
    ]


async def build_cycle_detail(
    db: AsyncSession, state: AuctionState, cycle: MonthlyCycle, flt: InstallmentFilter = InstallmentFilter.all
) -> CycleDetail:
    insts = (
        await db.execute(select(CycleInstallment).where(CycleInstallment.cycle_id == cycle.id))
    ).scalars().all()
    today = date.today()
    rows = []
    for i in insts:
        t, u = state.tickets[i.ticket_id]
        st = effective_status(i, cycle.due_date, today)
        if flt == InstallmentFilter.paid and st != InstallmentStatus.PAID:
            continue
        if flt == InstallmentFilter.pending and st == InstallmentStatus.PAID:
            continue
        rows.append(InstallmentOut(
            id=i.id, ticket_id=t.id, ticket_number=t.ticket_number, user_id=u.id, phone=u.phone,
            display_name=display_name(t, u), base_amount=i.base_amount, dividend_discount=i.dividend_discount,
            extra_charge=i.extra_charge, net_payable=i.net_payable, status=st, payment_mode=i.payment_mode,
            paid_via_vpa=i.paid_via_vpa, utr_reference=i.utr_reference, paid_at=i.paid_at,
        ))
    rows.sort(key=lambda r: r.ticket_number)
    return CycleDetail(
        **_summary_fields(
            cycle, winner_out(*state.tickets[cycle.winning_ticket_id]), progress_of(list(insts), cycle.due_date, today),
            edit_blocked_reason(state, cycle, list(insts)),
        ),
        net_surplus_amount=cycle.net_surplus_amount,
        installments=rows,
    )
