"""Shared chit logic: shadow-user resolution, ticket validation, response building."""
import uuid
from collections.abc import Iterable
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.chit_schemas import ChitDetail, ChitStatus, CommissionMode, MemberIn, Role, TicketOut
from app.models import ChittiGroup, ChittiTicket, User

HUNDRED = Decimal("100")
CENTS = Decimal("0.01")


def commission_per_month(group: ChittiGroup) -> Decimal:
    if group.commission_mode == CommissionMode.FIRST_CHIT_FREE:
        return Decimal("0.00")
    return (group.total_amount * group.commission_percentage / HUNDRED).quantize(CENTS)


async def resolve_users(db: AsyncSession, phones: Iterable[str]) -> dict[str, User]:
    """Look up users by phone; create unverified shadow users for unknown phones."""
    phones = set(phones)
    if not phones:
        return {}
    await db.execute(
        pg_insert(User)
        .values([{"phone": p, "is_verified": False} for p in phones])
        .on_conflict_do_nothing(index_elements=["phone"])
    )
    users = (await db.execute(select(User).where(User.phone.in_(phones)))).scalars().all()
    return {u.phone: u for u in users}


def validate_new_ticket_numbers(group: ChittiGroup, members: list[MemberIn], taken: set[int]) -> None:
    seen: set[int] = set()
    for m in members:
        n = m.ticket_number
        if n > group.total_months:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"ticket_number {n} is out of range (1..{group.total_months})",
            )
        if n in seen:
            raise HTTPException(status.HTTP_409_CONFLICT, f"Duplicate ticket_number {n} in request")
        if n in taken:
            raise HTTPException(status.HTTP_409_CONFLICT, f"ticket_number {n} is already assigned in this chit")
        seen.add(n)


async def add_tickets(db: AsyncSession, group: ChittiGroup, members: list[MemberIn]) -> None:
    users = await resolve_users(db, (m.phone for m in members))
    db.add_all(
        ChittiTicket(
            group_id=group.id,
            user_id=users[m.phone].id,
            ticket_number=m.ticket_number,
            member_alias=m.alias,
        )
        for m in members
    )
    await db.flush()


async def taken_ticket_numbers(db: AsyncSession, group_id: uuid.UUID) -> set[int]:
    rows = await db.execute(select(ChittiTicket.ticket_number).where(ChittiTicket.group_id == group_id))
    return set(rows.scalars().all())


async def refresh_fill_status(db: AsyncSession, group: ChittiGroup) -> None:
    """DRAFT groups auto-activate once every ticket slot is filled."""
    if group.status != ChitStatus.DRAFT:
        return
    filled = await db.scalar(select(func.count()).where(ChittiTicket.group_id == group.id))
    if filled == group.total_months:
        group.status = ChitStatus.ACTIVE


async def get_group_or_404(db: AsyncSession, group_id: uuid.UUID, *, for_update: bool = False) -> ChittiGroup:
    stmt = select(ChittiGroup).where(ChittiGroup.id == group_id)
    if for_update:
        stmt = stmt.with_for_update()
    group = (await db.execute(stmt)).scalar_one_or_none()
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Chit group not found")
    return group


async def require_access(db: AsyncSession, group: ChittiGroup, user: User) -> None:
    """Organizer or any ticket holder may read the group."""
    if group.owner_id == user.id:
        return
    holds = await db.scalar(
        select(func.count()).where(ChittiTicket.group_id == group.id, ChittiTicket.user_id == user.id)
    )
    if not holds:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You are not part of this chit")


def require_owner(group: ChittiGroup, user: User) -> None:
    if group.owner_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the organizer can perform this action")


def require_draft(group: ChittiGroup) -> None:
    if group.status != ChitStatus.DRAFT:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"Chit is {group.status}; roster can only be changed while DRAFT"
        )


async def build_detail(db: AsyncSession, group: ChittiGroup, viewer: User) -> ChitDetail:
    rows = (
        await db.execute(
            select(ChittiTicket, User)
            .join(User, User.id == ChittiTicket.user_id)
            .where(ChittiTicket.group_id == group.id)
            .order_by(ChittiTicket.ticket_number)
        )
    ).all()
    tickets = [
        TicketOut(
            id=t.id,
            ticket_number=t.ticket_number,
            user_id=u.id,
            phone=u.phone,
            display_name=u.name or t.member_alias or u.phone,
            member_alias=t.member_alias,
            is_verified_user=u.is_verified,
            is_owner_first_chit=t.is_owner_first_chit,
            has_won_auction=t.has_won_auction,
            won_in_month=t.won_in_month,
            status=t.status,
        )
        for t, u in rows
    ]
    filled = len(tickets)
    return ChitDetail(
        id=group.id,
        name=group.name,
        role=Role.ORGANIZER if group.owner_id == viewer.id else Role.MEMBER,
        status=group.status,
        total_amount=group.total_amount,
        total_months=group.total_months,
        base_monthly_amount=group.base_monthly_amount,
        chit_type=group.chit_type,
        commission_mode=group.commission_mode,
        commission_percentage=group.commission_percentage,
        commission_amount_per_month=commission_per_month(group),
        min_auction_amount=group.min_auction_amount,
        start_date=group.start_date,
        auction_day=group.auction_day,
        payment_due_day=group.payment_due_day,
        surplus_pool_balance=group.surplus_pool_balance,
        months_reduced=group.months_reduced,
        filled_slots=filled,
        remaining_slots=group.total_months - filled,
        my_ticket_numbers=[t.ticket_number for t in tickets if t.user_id == viewer.id],
        tickets=tickets,
    )
