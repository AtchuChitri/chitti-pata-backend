"""Delivers OTPs through Meta's WhatsApp Cloud API (approved authentication template)."""
import logging

import httpx
from fastapi import HTTPException, status

from app.config import get_settings

log = logging.getLogger(__name__)

NOT_ON_WHATSAPP = 131026  # Meta: message undeliverable (usually no WhatsApp account)


def build_payload(phone_e164: str, otp_code: str) -> dict:
    s = get_settings()
    components: list[dict] = [{"type": "body", "parameters": [{"type": "text", "text": otp_code}]}]
    if s.WHATSAPP_OTP_HAS_COPY_BUTTON:
        components.append(
            {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": otp_code}]}
        )
    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": phone_e164.lstrip("+"),  # Meta expects 919876543210
        "type": "template",
        "template": {
            "name": s.WHATSAPP_OTP_TEMPLATE,
            "language": {"code": s.WHATSAPP_TEMPLATE_LANGUAGE},
            "components": components,
        },
    }


async def send_whatsapp_otp_message(phone_e164: str, otp_code: str) -> str:
    """Send the OTP template; returns Meta's message id (wamid)."""
    s = get_settings()
    if not (s.WHATSAPP_PHONE_NUMBER_ID and s.WHATSAPP_ACCESS_TOKEN):
        log.error("WHATSAPP_ENABLED is true but WHATSAPP_PHONE_NUMBER_ID / WHATSAPP_ACCESS_TOKEN are not set")
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "OTP delivery is not configured")

    url = f"https://graph.facebook.com/{s.WHATSAPP_GRAPH_VERSION}/{s.WHATSAPP_PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {s.WHATSAPP_ACCESS_TOKEN}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(url, json=build_payload(phone_e164, otp_code), headers=headers)
    except httpx.HTTPError as exc:
        log.error("WhatsApp request failed: %s", type(exc).__name__)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Could not reach WhatsApp. Please try again.")

    try:
        body = response.json()
    except ValueError:
        body = {}

    if response.status_code >= 400:
        err = body.get("error", {}) if isinstance(body, dict) else {}
        log.error("WhatsApp send failed: http=%s code=%s msg=%s", response.status_code, err.get("code"), err.get("message"))
        if err.get("code") == NOT_ON_WHATSAPP:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "This mobile number is not registered on WhatsApp.")
        # Meta's error text can reference our templates/tokens: keep it in the log, not the response.
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Could not deliver the verification code. Please try again.")

    messages = body.get("messages", []) if isinstance(body, dict) else []
    return messages[0].get("id", "") if messages else ""
