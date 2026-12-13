"""OTP issuing and verification backed by the otp_requests table."""
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import OtpRequest
from app.services.whatsapp import send_whatsapp_otp_message


def hash_otp(phone: str, otp: str) -> str:
    """HMAC-SHA256(phone:otp). Keyed so a leaked table can't be brute-forced offline without the secret."""
    return hmac.new(get_settings().JWT_SECRET_KEY.encode(), f"{phone}:{otp}".encode(), hashlib.sha256).hexdigest()


def _generate_code() -> str:
    s = get_settings()
    if s.WHATSAPP_ENABLED:
        return "".join(secrets.choice("0123456789") for _ in range(s.OTP_LENGTH))
    if s.DEV_STATIC_OTP:
        return s.DEV_STATIC_OTP
    raise HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "OTP delivery is not configured (enable WhatsApp or set DEV_STATIC_OTP for local development)",
    )


async def issue_otp(db: AsyncSession, phone: str) -> tuple[str, str, str]:
    """Create and deliver an OTP. Returns (channel, message_id, code_used_for_length)."""
    s = get_settings()
    now = datetime.now(timezone.utc)
    code = _generate_code()

    # Serialize concurrent sends for one phone so the rate limit can't be raced.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:p))"), {"p": phone})

    # Housekeeping: purge long-expired rows so the table stays tiny without a cron job.
    await db.execute(delete(OtpRequest).where(OtpRequest.expires_at < now - timedelta(hours=1)))

    recent = await db.scalar(
        select(func.count(OtpRequest.id)).where(
            OtpRequest.phone == phone,
            OtpRequest.created_at >= now - timedelta(minutes=s.OTP_SEND_WINDOW_MINUTES),
        )
    )
    if (recent or 0) >= s.OTP_SEND_LIMIT:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"Too many OTP requests. Please wait {s.OTP_SEND_WINDOW_MINUTES} minutes before trying again.",
        )

    # Only the latest code may work.
    await db.execute(
        update(OtpRequest).where(OtpRequest.phone == phone, OtpRequest.is_used.is_(False)).values(is_used=True)
    )
    channel = "whatsapp" if s.WHATSAPP_ENABLED else "dev"
    db.add(OtpRequest(
        phone=phone, otp_hash=hash_otp(phone, code), channel=channel,
        expires_at=now + timedelta(seconds=s.OTP_TTL_SECONDS),
    ))
    await db.flush()

    # If delivery fails this raises before commit, so the row (and the rate-limit slot) is rolled back.
    message_id = await send_whatsapp_otp_message(phone, code) if s.WHATSAPP_ENABLED else ""
    await db.commit()
    return channel, message_id, code


async def consume_otp(db: AsyncSession, phone: str, otp: str) -> None:
    """Validate the code and delete its row. Raises HTTPException on any failure. Caller commits."""
    s = get_settings()
    now = datetime.now(timezone.utc)
    row = (
        await db.execute(
            select(OtpRequest)
            .where(OtpRequest.phone == phone, OtpRequest.is_used.is_(False), OtpRequest.expires_at > now)
            .order_by(OtpRequest.created_at.desc())
            .limit(1)
            .with_for_update()  # two simultaneous verifies must not both succeed
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "OTP expired or not found. Please request a new code.")

    if row.attempts >= s.OTP_MAX_ATTEMPTS:
        await db.delete(row)
        await db.commit()
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many wrong attempts. Please request a new OTP.")

    if not hmac.compare_digest(row.otp_hash, hash_otp(phone, otp)):
        row.attempts += 1
        await db.commit()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid verification code.")

    await db.delete(row)
