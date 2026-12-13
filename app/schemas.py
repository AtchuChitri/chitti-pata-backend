import re
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

PHONE_RE = re.compile(r"^[6-9]\d{9}$")
VPA_RE = re.compile(r"^[a-zA-Z0-9.\-_]{2,256}@[a-zA-Z][a-zA-Z0-9]{1,64}$")
MAX_VPAS = 5


def normalize_phone(raw: str) -> str:
    """Accept '9876543210', '+91 98765 43210', '09876543210' -> '+919876543210'."""
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if not PHONE_RE.match(digits):
        raise ValueError("Enter a valid 10-digit Indian mobile number")
    return f"+91{digits}"


class SendOtpRequest(BaseModel):
    phone: str = Field(examples=["9876543210"])

    @field_validator("phone")
    @classmethod
    def _normalize(cls, v: str) -> str:
        return normalize_phone(v)


class SendOtpResponse(BaseModel):
    message: str
    phone: str
    channel: str
    otp_length: int
    expires_in_seconds: int
    message_id: str | None = None  # Meta's wamid when sent via WhatsApp


class VerifyOtpRequest(BaseModel):
    phone: str = Field(examples=["9876543210"])
    otp: str = Field(examples=["1234"])
    device_name: str | None = Field(default=None, max_length=100, examples=["Pixel 8"])

    @field_validator("phone")
    @classmethod
    def _normalize(cls, v: str) -> str:
        return normalize_phone(v)

    @field_validator("otp")
    @classmethod
    def _otp_digits(cls, v: str) -> str:
        v = v.strip()
        if not v.isdigit() or not 4 <= len(v) <= 6:
            raise ValueError("OTP must be 4-6 digits")
        return v


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int  # seconds until the access token expires


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    phone: str
    name: str | None
    vpas: list[str]
    is_profile_complete: bool


class VerifyOtpResponse(BaseModel):
    tokens: TokenPair
    is_new_user: bool
    is_profile_complete: bool
    user: UserOut


class RefreshRequest(BaseModel):
    refresh_token: str


class UpdateProfileRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    vpas: list[str] | None = Field(default=None, min_length=1, max_length=MAX_VPAS)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = " ".join(v.split())
        if not v:
            raise ValueError("Name cannot be blank")
        return v

    @field_validator("vpas")
    @classmethod
    def _validate_vpas(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return v
        cleaned: list[str] = []
        for vpa in v:
            vpa = vpa.strip().lower()
            if not VPA_RE.match(vpa):
                raise ValueError(f"Invalid UPI ID: {vpa!r} (expected format like name@okhdfc)")
            if vpa not in cleaned:
                cleaned.append(vpa)
        return cleaned
