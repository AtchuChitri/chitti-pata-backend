from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    DATABASE_URL: str
    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 90

    # Dev only: used as the OTP when WHATSAPP_ENABLED is false. Leave empty in production.
    DEV_STATIC_OTP: str = ""
    OTP_LENGTH: int = 6
    OTP_TTL_SECONDS: int = 300
    OTP_MAX_ATTEMPTS: int = 5
    OTP_SEND_LIMIT: int = 3  # sends per phone per OTP_SEND_WINDOW_MINUTES
    OTP_SEND_WINDOW_MINUTES: int = 15

    # WhatsApp Cloud API (Meta) OTP delivery
    WHATSAPP_ENABLED: bool = False
    WHATSAPP_GRAPH_VERSION: str = "v27.0"
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_ACCESS_TOKEN: str = ""
    WHATSAPP_OTP_TEMPLATE: str = "chittipata_otp"
    WHATSAPP_TEMPLATE_LANGUAGE: str = "en"
    WHATSAPP_OTP_HAS_COPY_BUTTON: bool = True
    COUNTRY_CODE: str = "+91"

    # How long after recording an auction the organizer may still correct it.
    AUCTION_EDIT_WINDOW_HOURS: int = 24


@lru_cache
def get_settings() -> Settings:
    return Settings()
