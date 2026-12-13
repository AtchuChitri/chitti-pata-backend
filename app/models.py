"""ORM mappings for the existing tables (schema is owned by the DB, not created here)."""
import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import ARRAY, Boolean, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    phone: Mapped[str] = mapped_column(String(15), unique=True)
    name: Mapped[str | None] = mapped_column(String(100))
    vpas: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    is_verified: Mapped[bool] = mapped_column(Boolean, server_default="false")
    is_active: Mapped[bool] = mapped_column(Boolean, server_default="true")
    fcm_token: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    @property
    def is_profile_complete(self) -> bool:
        return bool(self.name and self.name.strip()) and len(self.vpas or []) > 0


class UserSession(Base):
    __tablename__ = "user_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"))
    refresh_token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    device_name: Mapped[str | None] = mapped_column(String(100))
    is_revoked: Mapped[bool] = mapped_column(Boolean, server_default="false")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChittiGroup(Base):
    __tablename__ = "chitti_groups"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(120))
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    total_months: Mapped[int] = mapped_column(Integer)
    base_monthly_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    chit_type: Mapped[str] = mapped_column(String(30))
    commission_mode: Mapped[str] = mapped_column(String(30))
    commission_percentage: Mapped[Decimal] = mapped_column(Numeric(5, 2), server_default="0.00")
    min_auction_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0.00")
    start_date: Mapped[date] = mapped_column(Date)
    auction_day: Mapped[int] = mapped_column(Integer, server_default="10")
    payment_due_day: Mapped[int] = mapped_column(Integer, server_default="15")
    surplus_pool_balance: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0.00")
    months_reduced: Mapped[int] = mapped_column(Integer, server_default="0")
    status: Mapped[str] = mapped_column(String(20), server_default="DRAFT")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChittiTicket(Base):
    __tablename__ = "chitti_tickets"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    group_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("chitti_groups.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"))
    ticket_number: Mapped[int] = mapped_column(Integer)
    member_alias: Mapped[str | None] = mapped_column(String(100))
    has_won_auction: Mapped[bool] = mapped_column(Boolean, server_default="false")
    won_in_month: Mapped[int | None] = mapped_column(Integer)
    is_owner_first_chit: Mapped[bool] = mapped_column(Boolean, server_default="false")
    status: Mapped[str] = mapped_column(String(20), server_default="ACTIVE")
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MonthlyCycle(Base):
    __tablename__ = "monthly_cycles"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    group_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("chitti_groups.id", ondelete="CASCADE"))
    cycle_number: Mapped[int] = mapped_column(Integer)
    is_extra_auction: Mapped[bool] = mapped_column(Boolean, server_default="false")
    winning_ticket_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("chitti_tickets.id", ondelete="RESTRICT"))
    winning_bid_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    commission_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0.00")
    net_surplus_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0.00")
    dividend_per_ticket: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0.00")
    extra_charge_per_ticket: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0.00")
    net_payable_per_ticket: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    winner_payout_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    payout_status: Mapped[str] = mapped_column(String(20), server_default="PENDING")
    payout_utr: Mapped[str | None] = mapped_column(String(100))
    payout_paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    auction_date: Mapped[date] = mapped_column(Date, server_default=func.current_date())
    due_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), server_default="COLLECTING")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CycleInstallment(Base):
    __tablename__ = "cycle_installments"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    cycle_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("monthly_cycles.id", ondelete="CASCADE"))
    group_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("chitti_groups.id", ondelete="CASCADE"))
    ticket_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("chitti_tickets.id", ondelete="RESTRICT"))
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"))
    base_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    dividend_discount: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0.00")
    extra_charge: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0.00")
    net_payable: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    status: Mapped[str] = mapped_column(String(20), server_default="PENDING")
    payment_mode: Mapped[str | None] = mapped_column(String(20))
    paid_via_vpa: Mapped[str | None] = mapped_column(String(100))
    utr_reference: Mapped[str | None] = mapped_column(String(100))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OtpRequest(Base):
    """One issued OTP. Only an HMAC of the code is stored; the row is deleted once verified."""
    __tablename__ = "otp_requests"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    phone: Mapped[str] = mapped_column(String(15), index=True)
    otp_hash: Mapped[str] = mapped_column(String(64))
    channel: Mapped[str] = mapped_column(String(20), server_default="whatsapp")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    is_used: Mapped[bool] = mapped_column(Boolean, server_default="false")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
