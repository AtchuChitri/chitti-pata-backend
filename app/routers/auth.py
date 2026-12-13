from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.models import User, UserSession
from app.schemas import (
    RefreshRequest,
    SendOtpRequest,
    SendOtpResponse,
    TokenPair,
    UserOut,
    VerifyOtpRequest,
    VerifyOtpResponse,
)
from app.security import create_access_token, hash_refresh_token, new_refresh_token
from app.services.otp import consume_otp, issue_otp

router = APIRouter(prefix="/auth", tags=["auth"])


async def _issue_session(db: AsyncSession, user: User, device_name: str | None) -> TokenPair:
    raw, digest = new_refresh_token()
    session = UserSession(
        user_id=user.id,
        refresh_token_hash=digest,
        device_name=device_name,
        expires_at=datetime.now(timezone.utc) + timedelta(days=get_settings().REFRESH_TOKEN_EXPIRE_DAYS),
    )
    db.add(session)
    await db.flush()  # populate session.id
    access, expires_in = create_access_token(user.id, session.id)
    return TokenPair(access_token=access, refresh_token=raw, expires_in=expires_in)


@router.post("/send-otp", response_model=SendOtpResponse)
async def send_otp(body: SendOtpRequest, db: AsyncSession = Depends(get_db)) -> SendOtpResponse:
    """Generate an OTP and deliver it on WhatsApp (dev: static code, nothing sent)."""
    channel, message_id, code = await issue_otp(db, body.phone)
    return SendOtpResponse(
        message="Verification code sent on WhatsApp" if channel == "whatsapp" else "Dev mode: use the static OTP",
        phone=body.phone, channel=channel, otp_length=len(code),
        expires_in_seconds=get_settings().OTP_TTL_SECONDS, message_id=message_id or None,
    )


@router.post("/verify-otp", response_model=VerifyOtpResponse)
async def verify(body: VerifyOtpRequest, db: AsyncSession = Depends(get_db)) -> VerifyOtpResponse:
    await consume_otp(db, body.phone, body.otp)

    now = datetime.now(timezone.utc)
    user = (await db.execute(select(User).where(User.phone == body.phone))).scalar_one_or_none()

    if user is None:
        # Brand-new user
        user = User(phone=body.phone, is_verified=True, last_login_at=now)
        db.add(user)
        is_new_user = True
    elif not user.is_verified:
        # Shadow user (added by someone else before they signed up) -> activate
        user.is_verified = True
        user.last_login_at = now
        is_new_user = True
    else:
        # Existing active user
        if not user.is_active:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Account is deactivated")
        user.last_login_at = now
        is_new_user = False

    await db.flush()
    tokens = await _issue_session(db, user, body.device_name)
    await db.commit()
    await db.refresh(user)

    return VerifyOtpResponse(
        tokens=tokens,
        is_new_user=is_new_user,
        is_profile_complete=user.is_profile_complete,
        user=UserOut.model_validate(user),
    )


@router.post("/refresh", response_model=TokenPair)
async def refresh(body: RefreshRequest, db: AsyncSession = Depends(get_db)) -> TokenPair:
    """Rotate the refresh token: old session is revoked, a new one is issued."""
    digest = hash_refresh_token(body.refresh_token)
    session = (
        await db.execute(
            select(UserSession).where(UserSession.refresh_token_hash == digest).with_for_update()
        )
    ).scalar_one_or_none()
    if session is None or session.is_revoked or session.expires_at <= datetime.now(timezone.utc):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired refresh token")

    user = await db.get(User, session.user_id)
    if user is None or not user.is_active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired refresh token")

    session.is_revoked = True
    tokens = await _issue_session(db, user, session.device_name)
    await db.commit()
    return tokens


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(body: RefreshRequest, db: AsyncSession = Depends(get_db)) -> None:
    await db.execute(
        update(UserSession)
        .where(UserSession.refresh_token_hash == hash_refresh_token(body.refresh_token))
        .values(is_revoked=True)
    )
    await db.commit()
