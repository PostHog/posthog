# ruff: noqa: F841
import httpx
import requests
from django.conf import settings

from posthog.egress.brevo.transport import brevo_request


def flagged_literal_url(api_key: str):
    # ruleid: brevo-api-calls-go-through-egress
    return requests.get("https://api.brevo.com/v3/contacts", headers={"api-key": api_key})


def flagged_f_string_url(api_key: str, list_id: int):
    # ruleid: brevo-api-calls-go-through-egress
    return requests.get(f"https://api.brevo.com/v3/contacts/lists/{list_id}", headers={"api-key": api_key})


def flagged_settings_url(api_key: str):
    # ruleid: brevo-api-calls-go-through-egress
    return requests.get(f"{settings.MESSAGING_BREVO_API_URL}/contacts", headers={"api-key": api_key})


def flagged_httpx(api_key: str):
    # ruleid: brevo-api-calls-go-through-egress-wide
    return httpx.get("https://api.brevo.com/v3/account", headers={"api-key": api_key})


def flagged_session(api_key: str):
    session = requests.Session()
    # ruleid: brevo-api-calls-go-through-egress-wide
    return session.get("https://api.brevo.com/v3/account", headers={"api-key": api_key})


def ok_through_transport(api_key: str):
    # ok: brevo-api-calls-go-through-egress
    return brevo_request("GET", "https://api.brevo.com/v3/account", source="test", headers={"api-key": api_key})


def ok_other_host():
    # ok: brevo-api-calls-go-through-egress
    return requests.get("https://example.com/v3/contacts")
