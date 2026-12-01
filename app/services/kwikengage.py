"""KwikEngage: send one WhatsApp template message.

Only this file knows KwikEngage's request format. The request (from their API docs,
"Template messages"):

  POST {KWIKENGAGE_BASE_URL}
  Content-Type: application/json
  Authorization: {KWIKENGAGE_API_KEY}

  {"to": "919845012345", "channel": "whatsapp",
   "content": {"type": "template",
               "template": {"template_id": "...", "language": "en",
                            "components": [{"type": "body",
                                            "parameters": [{"type": "text", "text": "..."}, ...]}]}},
   "meta_data": {"ticket_id": "crm-wa-42"}}

Template messages work at any time. Session messages ("type": "session") only reach someone who
messaged the business number in the last 24 hours, so alerts never use them.
"""
import json
import re
from dataclasses import dataclass

import httpx

from app.core.config import settings

MAX_PARAMETER_CHARS = 200
MAX_STORED_RESPONSE_CHARS = 2000


class KwikEngageError(Exception):
    """The message was not accepted. retryable: worth trying again later (network trouble,
    timeouts, 429, 5xx); not retryable: the request itself is wrong (bad template, bad number,
    bad API key) and will fail again the same way."""

    def __init__(self, message: str, *, retryable: bool, status_code: int | None = None,
                 response_text: str | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code
        self.response_text = response_text


@dataclass(frozen=True)
class SendResult:
    status_code: int
    response_text: str
    message_id: str | None


def clean_parameter(value) -> str:
    """WhatsApp rejects empty parameters and parameters with new lines, tabs or more than four
    spaces in a row: replace those, and use "-" for a missing value."""
    text = "" if value is None else str(value)
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r" {2,}", " ", text).strip()
    if len(text) > MAX_PARAMETER_CHARS:
        text = text[:MAX_PARAMETER_CHARS - 1] + "…"
    return text or "-"


def format_phone(e164: str) -> str:
    """"+919845012345" -> "919845012345" (KWIKENGAGE_PHONE_FORMAT=digits, the default) or
    unchanged (e164)."""
    if settings.KWIKENGAGE_PHONE_FORMAT == "e164":
        return e164
    return e164.lstrip("+")


def build_payload(to_e164: str, template_id: str, language: str, parameters: list[str],
                  ticket_id: str | None = None) -> dict:
    payload = {
        "to": format_phone(to_e164),
        "channel": "whatsapp",
        "content": {
            "type": "template",
            "template": {
                "template_id": template_id,
                "language": language,
                "components": [{
                    "type": "body",
                    "parameters": [{"type": "text", "text": clean_parameter(p)} for p in parameters],
                }],
            },
        },
    }
    if ticket_id:
        payload["meta_data"] = {"ticket_id": ticket_id}
    return payload


def _message_id(response_text: str) -> str | None:
    """Best effort: the id KwikEngage gives the message, if the response has one."""
    try:
        data = json.loads(response_text)
    except ValueError:
        return None
    for node in (data, data.get("data") if isinstance(data, dict) else None):
        if isinstance(node, dict):
            for key in ("message_id_attr", "message_id", "messageId", "wamid", "id"):
                if node.get(key) not in (None, ""):
                    return str(node[key])[:200]
    return None


def send_template(to_e164: str, template_id: str, language: str, parameters: list[str],
                  ticket_id: str | None = None, client: httpx.Client | None = None) -> SendResult:
    """Send one template message. Returns on 2xx; raises KwikEngageError otherwise.
    client: for tests (an httpx.Client with a MockTransport)."""
    if not settings.KWIKENGAGE_API_KEY:
        raise KwikEngageError("KWIKENGAGE_API_KEY is not set", retryable=False)
    headers = {"Content-Type": "application/json", "Authorization": settings.KWIKENGAGE_API_KEY}
    payload = build_payload(to_e164, template_id, language, parameters, ticket_id)
    try:
        if client is not None:
            response = client.post(settings.KWIKENGAGE_BASE_URL, json=payload, headers=headers)
        else:
            response = httpx.post(settings.KWIKENGAGE_BASE_URL, json=payload, headers=headers,
                                  timeout=settings.KWIKENGAGE_TIMEOUT_SECONDS)
    except httpx.HTTPError as exc:          # timeout, DNS, connection refused...
        raise KwikEngageError(f"Could not reach KwikEngage: {exc.__class__.__name__}: {exc}",
                              retryable=True) from None

    text = response.text[:MAX_STORED_RESPONSE_CHARS]
    if response.is_success:
        return SendResult(response.status_code, text, _message_id(response.text))
    retryable = response.status_code == 429 or response.status_code >= 500
    raise KwikEngageError(f"KwikEngage answered HTTP {response.status_code}", retryable=retryable,
                          status_code=response.status_code, response_text=text)
