"""Passbook: pending-first collection ledger for organizers, and dues history for members."""
import uuid
from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auction_schemas import InstallmentStatus
from app.auction_service import ZERO, display_name, effective_status
from app.chit_service import get_group_or_404, require_access
from app.collection_schemas import (
    ChitFilterPill,
    PaidMember,
    PassbookFilter,
    PassbookResponse,
    PassbookRole,
    PassbookSummary,
    PendingMember,
)
from app.database import get_db
from app.deps import get_current_user
from app.models import ChittiGroup, ChittiTicket, CycleInstallment, MonthlyCycle, User

router = APIRouter(tags=["passbook"])


def _period(year: int, month: int | None) -> tuple[date, date]:
    """Half-open [first_day, next_period_first_day) so the due_date index is usable."""
    if month is None:
        return date(year, 1, 1), date(year + 1, 1, 1)
    return date(year, month, 1), (date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1))


@router.get("/passbook", response_model=PassbookResponse)
async def passbook(
    year: int | None = Query(None, ge=2020, le=2100),
    month: int | None = Query(None, ge=1, le=12),
    full_year: bool = False,
    group_id: uuid.UUID | None = None,
    role: PassbookRole = PassbookRole.organizer,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PassbookResponse:
    """Installments due in the period (by cycle due_date).

    organizer: dues members owe in chits I organize (my own auto-paid tickets excluded).
    member:    my own dues in chits organized by others.
    """
    today = date.today()
    year = year or today.year
    month = None if full_year else (month or today.month)
    start, end = _period(year, month)
    if group_id:
        await require_access(db, await get_group_or_404(db, group_id), user)

    stmt = (
        select(CycleInstallment, MonthlyCycle, ChittiGroup, ChittiTicket, User)
        .join(MonthlyCycle, MonthlyCycle.id == CycleInstallment.cycle_id)
        .join(ChittiGroup, ChittiGroup.id == CycleInstallment.group_id)
        .join(ChittiTicket, ChittiTicket.id == CycleInstallment.ticket_id)
        .join(User, User.id == CycleInstallment.user_id)
        .where(MonthlyCycle.due_date >= start, MonthlyCycle.due_date < end)
    )
    if role == PassbookRole.organizer:
        stmt = stmt.where(ChittiGroup.owner_id == user.id, CycleInstallment.user_id != user.id)
    else:
        stmt = stmt.where(CycleInstallment.user_id == user.id, ChittiGroup.owner_id != user.id)
    rows = (await db.execute(stmt)).all()

    # Pills cover every chit in the period; totals and lists honour group_id.
    pills: dict[uuid.UUID, ChitFilterPill] = {}
    pending: list[PendingMember] = []
    paid: list[PaidMember] = []
    for inst, cyc, grp, t, u in rows:
        st = effective_status(inst, cyc.due_date, today)
        pill = pills.setdefault(grp.id, ChitFilterPill(group_id=grp.id, name=grp.name, pending_count=0))
        if st != InstallmentStatus.PAID:
            pill.pending_count += 1
        if group_id and grp.id != group_id:
            continue
        common = dict(
            installment_id=inst.id, group_id=grp.id, group_name=grp.name, cycle_number=cyc.cycle_number,
            is_extra_auction=cyc.is_extra_auction, ticket_id=t.id, ticket_number=t.ticket_number,
            member_name=display_name(t, u), phone=u.phone, net_payable=inst.net_payable,
            due_date=cyc.due_date, status=st,
        )
        if st == InstallmentStatus.PAID:
            paid.append(PaidMember(
                **common, payment_mode=inst.payment_mode, paid_via_vpa=inst.paid_via_vpa,
                utr_reference=inst.utr_reference, paid_at=inst.paid_at,
            ))
        else:
            pending.append(PendingMember(
                **common, base_amount=inst.base_amount, dividend_discount=inst.dividend_discount,
                extra_charge=inst.extra_charge,
            ))

    pending.sort(key=lambda r: (r.due_date, r.group_name, r.ticket_number))
    paid.sort(key=lambda r: (r.group_name, r.ticket_number))
    paid.sort(key=lambda r: r.paid_at.timestamp() if r.paid_at else 0, reverse=True)  # stable: paid_at DESC first

    to_collect = sum((r.net_payable for r in pending), ZERO)
    collected = sum((r.net_payable for r in paid), ZERO)
    chit_filters = [ChitFilterPill(group_id=None, name="All Chits", pending_count=sum(p.pending_count for p in pills.values()))]
    chit_filters += sorted(pills.values(), key=lambda p: p.name.lower())
    return PassbookResponse(
        filter=PassbookFilter(year=year, month=month, full_year=full_year, group_id=group_id, role=role),
        summary=PassbookSummary(
            to_collect_amount=to_collect, pending_count=len(pending),
            overdue_count=sum(r.status == InstallmentStatus.OVERDUE for r in pending),
            already_collected_amount=collected, paid_count=len(paid), total_expected_amount=to_collect + collected,
        ),
        chit_filters=chit_filters,
        pending_members=pending,
        paid_members=paid,
    )
