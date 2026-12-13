import uuid
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, Field, PlainSerializer, field_validator, model_validator

from app.schemas import normalize_phone

# Money is Decimal internally; serialized as a JSON number (e.g. 100000.0) for the app.
Money = Annotated[Decimal, PlainSerializer(float, return_type=float, when_used="json")]
MoneyIn = Annotated[Decimal, Field(max_digits=12, decimal_places=2)]


class ChitType(StrEnum):
    DIVIDEND_DISTRIBUTE = "DIVIDEND_DISTRIBUTE"
    EXTRA_AUCTION = "EXTRA_AUCTION"


class CommissionMode(StrEnum):
    PERCENTAGE = "PERCENTAGE"
    FIRST_CHIT_FREE = "FIRST_CHIT_FREE"


class ChitStatus(StrEnum):
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


class Role(StrEnum):
    ORGANIZER = "ORGANIZER"
    MEMBER = "MEMBER"


class RoleFilter(StrEnum):
    all = "all"
    organizing = "organizing"
    joined = "joined"


# ---------- requests ----------

class MemberIn(BaseModel):
    ticket_number: int = Field(ge=1, le=120)
    phone: str = Field(examples=["9123456780"])
    alias: str | None = Field(default=None, max_length=100)

    @field_validator("phone")
    @classmethod
    def _normalize(cls, v: str) -> str:
        return normalize_phone(v)

    @field_validator("alias")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        return " ".join(v.split()) or None if v else None


class ChitRulesIn(BaseModel):
    """Group rules shared by create (POST /chits) and edit (PATCH /chits/{id})."""

    name: str = Field(min_length=1, max_length=120)
    total_amount: MoneyIn = Field(gt=0)
    total_months: int = Field(ge=2, le=120)
    base_monthly_amount: MoneyIn = Field(gt=0)
    chit_type: ChitType
    commission_mode: CommissionMode
    commission_percentage: Annotated[Decimal, Field(ge=0, le=50, max_digits=5, decimal_places=2)] = Decimal("0")
    min_auction_amount: MoneyIn = Field(default=Decimal("0"), ge=0)
    start_date: date
    auction_day: int = Field(default=10, ge=1, le=28)
    payment_due_day: int = Field(default=15, ge=1, le=28)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("Name cannot be blank")
        return v

    @model_validator(mode="after")
    def _business_rules(self) -> "ChitRulesIn":
        if self.total_amount != self.total_months * self.base_monthly_amount:
            raise ValueError(
                f"total_amount ({self.total_amount}) must equal total_months x base_monthly_amount "
                f"({self.total_months} x {self.base_monthly_amount} = {self.total_months * self.base_monthly_amount})"
            )
        if self.commission_mode == CommissionMode.PERCENTAGE and self.commission_percentage <= 0:
            raise ValueError("commission_percentage must be > 0 and <= 50 for PERCENTAGE mode")
        if self.commission_mode == CommissionMode.FIRST_CHIT_FREE and self.commission_percentage != 0:
            raise ValueError("commission_percentage must be 0 for FIRST_CHIT_FREE mode")
        if self.min_auction_amount >= self.total_amount:
            raise ValueError("min_auction_amount must be less than total_amount")
        return self


class CreateChitRequest(ChitRulesIn):
    members: list[MemberIn] = Field(default_factory=list, max_length=120)


class UpdateChitRequest(ChitRulesIn):
    """Full replacement of a DRAFT chit's rules (the roster is unchanged)."""


class AddMembersRequest(BaseModel):
    members: list[MemberIn] = Field(min_length=1, max_length=120)


# ---------- responses ----------

class TicketOut(BaseModel):
    id: uuid.UUID
    ticket_number: int
    user_id: uuid.UUID
    phone: str
    display_name: str
    member_alias: str | None
    is_verified_user: bool
    is_owner_first_chit: bool
    has_won_auction: bool
    won_in_month: int | None
    status: str


class ChitDetail(BaseModel):
    id: uuid.UUID
    name: str
    role: Role
    status: ChitStatus
    total_amount: Money
    total_months: int
    base_monthly_amount: Money
    chit_type: ChitType
    commission_mode: CommissionMode
    commission_percentage: Money
    commission_amount_per_month: Money
    min_auction_amount: Money
    start_date: date
    auction_day: int
    payment_due_day: int
    surplus_pool_balance: Money
    months_reduced: int
    filled_slots: int
    remaining_slots: int
    my_ticket_numbers: list[int]
    tickets: list[TicketOut]


class ChitSummaryItem(BaseModel):
    id: uuid.UUID
    name: str
    role: Role
    status: ChitStatus
    total_amount: Money
    total_months: int
    base_monthly_amount: Money
    chit_type: ChitType
    commission_mode: CommissionMode
    start_date: date
    auction_day: int
    payment_due_day: int
    filled_slots: int
    remaining_slots: int
    my_ticket_count: int
    monthly_amount: Money  # unpaid dues from recorded auctions: organizer = to collect from others, member = my due


class DashboardSummary(BaseModel):
    to_collect: Money
    my_due: Money
    organizing_count: int
    joined_count: int


class LiveAuction(BaseModel):
    group_id: uuid.UUID
    group_name: str
    role: Role
    cycle_number: int
    scheduled_date: date
    days_until: int  # negative = scheduled date has passed and the auction is not recorded yet


class DashboardResponse(BaseModel):
    summary: DashboardSummary
    live_auctions: list[LiveAuction]
    chits: list[ChitSummaryItem]
