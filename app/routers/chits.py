import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.chit_schemas import (
    AddMembersRequest,
    ChitDetail,
    ChitStatus,
    ChitSummaryItem,
    CommissionMode,
    CreateChitRequest,
    DashboardResponse,
    DashboardSummary,
    LiveAuction,
    Role,
    RoleFilter,
    UpdateChitRequest,
)
from app.chit_service import (
    add_tickets,
    build_detail,
    get_group_or_404,
    refresh_fill_status,
    require_draft,
    require_owner,
    taken_ticket_numbers,
    validate_new_ticket_numbers,
)
from app.database import get_db
from app.deps import get_current_user
from app.auction_service import scheduled_auction_date
from app.models import ChittiGroup, ChittiTicket, CycleInstallment, MonthlyCycle, User

router = APIRouter(prefix="/chits", tags=["chits"])

TICKET_CONFLICT = HTTPException(status.HTTP_409_CONFLICT, "Ticket number already assigned in this chit")


@router.post("", response_model=ChitDetail, status_code=status.HTTP_201_CREATED)
async def create_chit(
    body: CreateChitRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ChitDetail:
    group = ChittiGroup(
        owner_id=user.id,
        status=ChitStatus.DRAFT,
        **body.model_dump(exclude={"members"}),
    )
    db.add(group)
    await db.flush()

    reserved: set[int] = set()
    if body.commission_mode == CommissionMode.FIRST_CHIT_FREE:
        db.add(
            ChittiTicket(
                group_id=group.id,
                user_id=user.id,
                ticket_number=1,
                is_owner_first_chit=True,
                has_won_auction=True,
                won_in_month=1,
            )
        )
        reserved.add(1)

    if reserved and any(m.ticket_number == 1 for m in body.members):
        raise HTTPException(status.HTTP_409_CONFLICT, "Ticket #1 is reserved for the organizer in FIRST_CHIT_FREE mode")
    validate_new_ticket_numbers(group, body.members, reserved)

    try:
        await add_tickets(db, group, body.members)
        await refresh_fill_status(db, group)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise TICKET_CONFLICT
    await db.refresh(group)
    return await build_detail(db, group, user)


@router.get("", response_model=DashboardResponse)
async def list_chits(
    role: RoleFilter = Query(RoleFilter.all),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DashboardResponse:
    visible = (ChitStatus.DRAFT, ChitStatus.ACTIVE)

    organizing = (
        (await db.execute(select(ChittiGroup).where(ChittiGroup.owner_id == user.id, ChittiGroup.status.in_(visible))))
        .scalars()
        .all()
    )
    joined = (
        (
            await db.execute(
                select(ChittiGroup)
                .where(
                    ChittiGroup.owner_id != user.id,
                    ChittiGroup.status.in_(visible),
                    ChittiGroup.id.in_(select(ChittiTicket.group_id).where(ChittiTicket.user_id == user.id)),
                )
            )
        )
        .scalars()
        .all()
    )

    ids = [g.id for g in (*organizing, *joined)]
    filled: dict[uuid.UUID, int] = {}
    mine: dict[uuid.UUID, int] = {}
    pending: dict[uuid.UUID, Decimal] = {}
    last_regular: dict[uuid.UUID, int] = {}
    if ids:
        org_ids = [g.id for g in organizing]
        unpaid = CycleInstallment.status != "PAID"
        # Organizer: what others still owe in my groups. Member: what I still owe.
        pending = dict(
            (await db.execute(
                select(CycleInstallment.group_id, func.sum(CycleInstallment.net_payable))
                .where(CycleInstallment.group_id.in_(org_ids), CycleInstallment.user_id != user.id, unpaid)
                .group_by(CycleInstallment.group_id)
            )).all()
        ) if org_ids else {}
        pending |= dict(
            (await db.execute(
                select(CycleInstallment.group_id, func.sum(CycleInstallment.net_payable))
                .where(CycleInstallment.group_id.in_([g.id for g in joined]), CycleInstallment.user_id == user.id, unpaid)
                .group_by(CycleInstallment.group_id)
            )).all()
        )
        last_regular = dict(
            (await db.execute(
                select(MonthlyCycle.group_id, func.max(MonthlyCycle.cycle_number))
                .where(MonthlyCycle.group_id.in_(ids), MonthlyCycle.is_extra_auction.is_(False))
                .group_by(MonthlyCycle.group_id)
            )).all()
        )
        filled = dict(
            (await db.execute(
                select(ChittiTicket.group_id, func.count()).where(ChittiTicket.group_id.in_(ids)).group_by(ChittiTicket.group_id)
            )).all()
        )
        mine = dict(
            (await db.execute(
                select(ChittiTicket.group_id, func.count())
                .where(ChittiTicket.group_id.in_(ids), ChittiTicket.user_id == user.id)
                .group_by(ChittiTicket.group_id)
            )).all()
        )

    def item(g: ChittiGroup, r: Role) -> ChitSummaryItem:
        f, m = filled.get(g.id, 0), mine.get(g.id, 0)
        monthly = pending.get(g.id, Decimal("0.00"))
        return ChitSummaryItem(
            id=g.id, name=g.name, role=r, status=g.status,
            total_amount=g.total_amount, total_months=g.total_months, base_monthly_amount=g.base_monthly_amount,
            chit_type=g.chit_type, commission_mode=g.commission_mode, start_date=g.start_date,
            auction_day=g.auction_day, payment_due_day=g.payment_due_day,
            filled_slots=f, remaining_slots=g.total_months - f, my_ticket_count=m, monthly_amount=monthly,
        )

    org_items = [item(g, Role.ORGANIZER) for g in organizing]
    join_items = [item(g, Role.MEMBER) for g in joined]
    summary = DashboardSummary(
        to_collect=sum((i.monthly_amount for i in org_items), Decimal("0.00")),
        my_due=sum((i.monthly_amount for i in join_items), Decimal("0.00")),
        organizing_count=len(org_items),
        joined_count=len(join_items),
    )

    chits = {RoleFilter.all: org_items + join_items, RoleFilter.organizing: org_items, RoleFilter.joined: join_items}[role]
    chits.sort(key=lambda i: (i.status != ChitStatus.ACTIVE, i.name.lower()))

    today = date.today()
    live: list[LiveAuction] = []
    for g, r in [*((g, Role.ORGANIZER) for g in organizing), *((g, Role.MEMBER) for g in joined)]:
        n = last_regular.get(g.id, 0) + 1
        if g.status != ChitStatus.ACTIVE or n > g.total_months - g.months_reduced:
            continue
        if role == RoleFilter.organizing and r != Role.ORGANIZER or role == RoleFilter.joined and r != Role.MEMBER:
            continue
        when = scheduled_auction_date(g, n)
        live.append(LiveAuction(
            group_id=g.id, group_name=g.name, role=r, cycle_number=n, scheduled_date=when, days_until=(when - today).days,
        ))
    live.sort(key=lambda a: a.scheduled_date)
    return DashboardResponse(summary=summary, live_auctions=live, chits=chits)


@router.get("/{group_id}", response_model=ChitDetail)
async def get_chit(
    group_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ChitDetail:
    group = await get_group_or_404(db, group_id)
    if group.owner_id != user.id:
        is_member = await db.scalar(
            select(func.count()).where(ChittiTicket.group_id == group_id, ChittiTicket.user_id == user.id)
        )
        if not is_member:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You are not part of this chit")
    return await build_detail(db, group, user)


@router.patch("/{group_id}", response_model=ChitDetail)
async def update_chit(
    group_id: uuid.UUID,
    body: UpdateChitRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ChitDetail:
    """Edit a DRAFT chit's rules. Organizer-only; existing tickets are kept.

    - Fewer months than an assigned ticket number -> 409 (remove those tickets first).
    - PERCENTAGE -> FIRST_CHIT_FREE reserves Ticket #1 for the organizer (409 if a member holds it).
    - FIRST_CHIT_FREE -> PERCENTAGE releases the organizer's first-chit ticket.
    """
    group = await get_group_or_404(db, group_id, for_update=True)
    require_owner(group, user)
    require_draft(group)

    tickets = (
        (await db.execute(select(ChittiTicket).where(ChittiTicket.group_id == group.id))).scalars().all()
    )
    too_high = sorted(t.ticket_number for t in tickets if t.ticket_number > body.total_months)
    if too_high:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Remove ticket(s) {', '.join(f'#{n}' for n in too_high)} before reducing months to {body.total_months}",
        )

    was_free = group.commission_mode == CommissionMode.FIRST_CHIT_FREE
    now_free = body.commission_mode == CommissionMode.FIRST_CHIT_FREE
    if was_free and not now_free:
        for t in tickets:
            if t.is_owner_first_chit:
                await db.delete(t)
    elif now_free and not was_free:
        first = next((t for t in tickets if t.ticket_number == 1), None)
        if first is not None and first.user_id != user.id:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Ticket #1 is assigned to a member; remove it to use FIRST_CHIT_FREE",
            )
        if first is None:
            first = ChittiTicket(group_id=group.id, user_id=user.id, ticket_number=1)
            db.add(first)
        first.is_owner_first_chit = True
        first.has_won_auction = True
        first.won_in_month = 1

    for field, value in body.model_dump().items():
        setattr(group, field, value)
    group.updated_at = datetime.now(timezone.utc)

    await db.flush()
    await refresh_fill_status(db, group)
    await db.commit()
    await db.refresh(group)
    return await build_detail(db, group, user)


@router.post("/{group_id}/members", response_model=ChitDetail)
async def add_members(
    group_id: uuid.UUID,
    body: AddMembersRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ChitDetail:
    group = await get_group_or_404(db, group_id, for_update=True)
    require_owner(group, user)
    require_draft(group)
    validate_new_ticket_numbers(group, body.members, await taken_ticket_numbers(db, group.id))
    try:
        await add_tickets(db, group, body.members)
        await refresh_fill_status(db, group)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise TICKET_CONFLICT
    await db.refresh(group)
    return await build_detail(db, group, user)


@router.delete("/{group_id}/tickets/{ticket_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_ticket(
    group_id: uuid.UUID,
    ticket_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    group = await get_group_or_404(db, group_id, for_update=True)
    require_owner(group, user)
    require_draft(group)
    ticket = await db.get(ChittiTicket, ticket_id)
    if ticket is None or ticket.group_id != group.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ticket not found")
    if ticket.is_owner_first_chit:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The organizer's first-chit ticket cannot be removed")
    await db.delete(ticket)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{group_id}/activate", response_model=ChitDetail)
async def activate_chit(
    group_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ChitDetail:
    group = await get_group_or_404(db, group_id, for_update=True)
    require_owner(group, user)
    if group.status != ChitStatus.DRAFT:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Chit is already {group.status}")
    filled = await db.scalar(select(func.count()).where(ChittiTicket.group_id == group.id))
    if filled != group.total_months:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"All ticket slots must be filled before activation ({filled}/{group.total_months} filled)",
        )
    group.status = ChitStatus.ACTIVE
    await db.commit()
    await db.refresh(group)
    return await build_detail(db, group, user)
