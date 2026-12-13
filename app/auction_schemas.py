import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, Field, model_validator

from app.chit_schemas import Money, MoneyIn


class CycleStatus(StrEnum):
    COLLECTING = "COLLECTING"
    COMPLETED = "COMPLETED"


class PayoutStatus(StrEnum):
    PENDING = "PENDING"
    PAID = "PAID"


class InstallmentStatus(StrEnum):
    PENDING = "PENDING"
    PAID = "PAID"
    OVERDUE = "OVERDUE"


class InstallmentFilter(StrEnum):
    all = "all"
    paid = "paid"
    pending = "pending"  # includes overdue


# ---------- requests ----------

class AuctionRequest(BaseModel):
    cycle_number: int = Field(ge=1, le=120)
    winning_ticket_id: uuid.UUID
    winning_bid_amount: MoneyIn = Field(ge=0)
    is_extra_auction: bool = False
    auction_date: date | None = None  # default: scheduled date (regular) / today (extra)
    due_date: date | None = None  # default: next payment_due_day on/after auction_date

    @model_validator(mode="after")
    def _dates(self) -> "AuctionRequest":
        if self.auction_date and self.due_date and self.due_date < self.auction_date:
            raise ValueError("due_date cannot be before auction_date")
        return self


class EditAuctionRequest(BaseModel):
    """Correct a recorded auction (same cycle): winner, bid and optionally dates."""
    winning_ticket_id: uuid.UUID
    winning_bid_amount: MoneyIn = Field(ge=0)
    auction_date: date | None = None
    due_date: date | None = None

    @model_validator(mode="after")
    def _dates(self) -> "EditAuctionRequest":
        if self.auction_date and self.due_date and self.due_date < self.auction_date:
            raise ValueError("due_date cannot be before auction_date")
        return self


# ---------- responses ----------

class WinnerOut(BaseModel):
    ticket_id: uuid.UUID
    ticket_number: int
    user_id: uuid.UUID
    phone: str
    display_name: str
    primary_vpa: str | None


class AuctionSettlementPreview(BaseModel):
    cycle_number: int
    is_extra_auction: bool
    winner: WinnerOut
    is_final_ticket: bool
    winning_bid_amount: Money
    winner_payout_amount: Money
    commission_amount: Money
    net_surplus_amount: Money
    dividend_per_ticket: Money
    extra_charge_per_ticket: Money
    net_payable_per_ticket: Money
    paying_tickets: int
    total_collection_expected: Money
    surplus_pool_used: Money
    current_surplus_pool: Money
    updated_surplus_pool: Money
    months_reduced_after: int
    can_trigger_extra_auction: bool
    auction_date: date
    due_date: date


class CollectionProgress(BaseModel):
    total_count: int
    paid_count: int
    pending_count: int
    overdue_count: int
    total_expected_amount: Money
    total_collected_amount: Money
    total_pending_amount: Money


class InstallmentOut(BaseModel):
    id: uuid.UUID
    ticket_id: uuid.UUID
    ticket_number: int
    user_id: uuid.UUID
    phone: str
    display_name: str
    base_amount: Money
    dividend_discount: Money
    extra_charge: Money
    net_payable: Money
    status: InstallmentStatus
    payment_mode: str | None
    paid_via_vpa: str | None
    utr_reference: str | None
    paid_at: datetime | None


class CycleSummary(BaseModel):
    id: uuid.UUID
    cycle_number: int
    is_extra_auction: bool
    status: CycleStatus
    auction_date: date
    due_date: date
    winner: WinnerOut
    winning_bid_amount: Money
    winner_payout_amount: Money
    commission_amount: Money
    dividend_per_ticket: Money
    extra_charge_per_ticket: Money
    net_payable_per_ticket: Money
    payout_status: PayoutStatus
    payout_utr: str | None
    payout_paid_at: datetime | None
    progress: CollectionProgress
    created_at: datetime
    edit_deadline: datetime
    can_edit: bool  # organizer may still correct it (see edit_blocked_reason)
    edit_blocked_reason: str | None


class CycleDetail(CycleSummary):
    net_surplus_amount: Money
    installments: list[InstallmentOut]


class UnwonTicket(BaseModel):
    ticket_id: uuid.UUID
    ticket_number: int
    display_name: str


class NextAuction(BaseModel):
    cycle_number: int
    scheduled_date: date
    is_final_ticket: bool
    min_bid_amount: Money
    eligible_tickets: list[UnwonTicket]


class AuctionTracker(BaseModel):
    group_id: uuid.UUID
    group_status: str
    chit_type: str
    total_months: int
    months_reduced: int
    effective_months: int
    completed_auctions: int
    remaining_auctions: int
    surplus_pool_balance: Money
    total_payout_disbursed: Money
    total_commission_earned: Money
    next_auction: NextAuction | None
    can_trigger_extra_auction: bool
    cycles: list[CycleSummary]

