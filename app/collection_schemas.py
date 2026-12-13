"""Schemas for the Passbook screen and the collection actions (mark-paid, match-vpa, upi-intent, payout)."""
import re
import uuid
from datetime import date, datetime
from enum import StrEnum

from pydantic import BaseModel, Field, field_validator, model_validator

from app.auction_schemas import CycleStatus, InstallmentStatus, PayoutStatus
from app.chit_schemas import Money, MoneyIn
from app.schemas import VPA_RE

UTR_RE = re.compile(r"^[A-Za-z0-9]{6,35}$")


def _clean_vpa(v: str | None) -> str | None:
    if v is None or not v.strip():
        return None
    v = v.strip().lower()
    if not VPA_RE.match(v):
        raise ValueError(f"Invalid UPI ID: {v}")
    return v


def _clean_utr(v: str | None) -> str | None:
    if v is None or not v.strip():
        return None
    v = v.strip()
    if not UTR_RE.match(v):
        raise ValueError("UTR must be 6-35 letters or digits")
    return v


# ---------- passbook ----------

class PassbookRole(StrEnum):
    organizer = "organizer"
    member = "member"


class PassbookFilter(BaseModel):
    year: int
    month: int | None  # null when full_year=true
    full_year: bool
    group_id: uuid.UUID | None
    role: PassbookRole


class PassbookSummary(BaseModel):
    to_collect_amount: Money
    pending_count: int
    overdue_count: int
    already_collected_amount: Money
    paid_count: int
    total_expected_amount: Money


class ChitFilterPill(BaseModel):
    group_id: uuid.UUID | None  # null = "All Chits"
    name: str
    pending_count: int


class _PassbookRow(BaseModel):
    installment_id: uuid.UUID
    group_id: uuid.UUID
    group_name: str
    cycle_number: int
    is_extra_auction: bool
    ticket_id: uuid.UUID
    ticket_number: int
    member_name: str
    phone: str
    net_payable: Money
    due_date: date
    status: InstallmentStatus


class PendingMember(_PassbookRow):
    base_amount: Money
    dividend_discount: Money
    extra_charge: Money


class PaidMember(_PassbookRow):
    payment_mode: str | None
    paid_via_vpa: str | None
    utr_reference: str | None
    paid_at: datetime | None


class PassbookResponse(BaseModel):
    filter: PassbookFilter
    summary: PassbookSummary
    chit_filters: list[ChitFilterPill]
    pending_members: list[PendingMember]
    paid_members: list[PaidMember]


# ---------- mark-paid ----------

class PaymentMode(StrEnum):
    CASH = "CASH"
    UPI_MANUAL = "UPI_MANUAL"


class MarkPaidRequest(BaseModel):
    payment_mode: PaymentMode = PaymentMode.CASH
    paid_via_vpa: str | None = Field(default=None, examples=["venkat.wife@okaxis"])
    utr_reference: str | None = Field(default=None, examples=["634599887766"])
    learn_vpa: bool = False
    paid_at: datetime | None = None  # organizer may back-date; defaults to now

    @field_validator("paid_via_vpa")
    @classmethod
    def _vpa(cls, v: str | None) -> str | None:
        return _clean_vpa(v)

    @field_validator("utr_reference")
    @classmethod
    def _utr(cls, v: str | None) -> str | None:
        return _clean_utr(v)

    @model_validator(mode="after")
    def _consistent(self) -> "MarkPaidRequest":
        if self.payment_mode == PaymentMode.CASH and (self.paid_via_vpa or self.learn_vpa):
            raise ValueError("paid_via_vpa / learn_vpa apply only to UPI payments")
        if self.learn_vpa and not self.paid_via_vpa:
            raise ValueError("learn_vpa needs paid_via_vpa")
        return self


class MarkPaidResponse(BaseModel):
    installment_id: uuid.UUID
    status: InstallmentStatus
    payment_mode: str
    paid_via_vpa: str | None
    utr_reference: str | None
    paid_at: datetime
    vpa_learned: bool
    cycle_status: CycleStatus


# ---------- match-vpa ----------

class UpiTransaction(BaseModel):
    payer_vpa: str
    amount: MoneyIn = Field(gt=0)
    utr_reference: str
    paid_at: datetime | None = None

    @field_validator("payer_vpa")
    @classmethod
    def _vpa(cls, v: str | None) -> str | None:
        return _clean_vpa(v)

    @field_validator("utr_reference")
    @classmethod
    def _utr(cls, v: str | None) -> str | None:
        return _clean_utr(v)


class MatchVpaRequest(BaseModel):
    transactions: list[UpiTransaction] = Field(min_length=1, max_length=500)


class UnmatchedReason(StrEnum):
    DUPLICATE_UTR = "DUPLICATE_UTR"
    VPA_NOT_LINKED_TO_PENDING_MEMBER = "VPA_NOT_LINKED_TO_PENDING_MEMBER"
    VPA_LINKED_TO_MULTIPLE_MEMBERS = "VPA_LINKED_TO_MULTIPLE_MEMBERS"
    AMOUNT_MISMATCH = "AMOUNT_MISMATCH"


class MatchedTxn(BaseModel):
    utr_reference: str
    payer_vpa: str
    ticket_number: int  # first ticket covered
    ticket_numbers: list[int]  # all tickets covered (combined payment)
    member_name: str
    amount: Money


class UnmatchedTxn(BaseModel):
    utr_reference: str
    payer_vpa: str
    amount: Money
    reason: UnmatchedReason


class MatchVpaResponse(BaseModel):
    matched_count: int
    unmatched_count: int
    matched: list[MatchedTxn]
    unmatched: list[UnmatchedTxn]
    cycle_status: CycleStatus


# ---------- upi-intent ----------

class UpiPurpose(StrEnum):
    MEMBER_PAY = "MEMBER_PAY"
    WINNER_PAYOUT = "WINNER_PAYOUT"


class UpiIntentResponse(BaseModel):
    purpose: UpiPurpose
    payee_name: str
    payee_vpa: str
    amount: str  # "4500.00" — exact string placed in the URI
    transaction_note: str
    upi_uri: str


# ---------- payout ----------

class PayoutRequest(BaseModel):
    payout_utr: str = Field(examples=["634588776655"])

    @field_validator("payout_utr")
    @classmethod
    def _utr(cls, v: str) -> str:
        v = _clean_utr(v)
        if v is None:
            raise ValueError("payout_utr is required")
        return v


class PayoutResponse(BaseModel):
    cycle_id: uuid.UUID
    cycle_number: int
    is_extra_auction: bool
    winner_name: str
    winner_payout_amount: Money
    payout_status: PayoutStatus
    payout_utr: str | None
    payout_paid_at: datetime | None
    cycle_status: CycleStatus
