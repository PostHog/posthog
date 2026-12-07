# Test cases for brevo-api-calls-go-through-egress and its -wide twin.
# ruff: noqa: F841, E501
import httpx
import aiohttp
import requests
import urllib.request
from urllib.request import urlopen

from posthog.egress.brevo import brevo_request

BREVO_API = "https://api.brevo.com/v3"
BREVO_CONTACTS_URL = "https://api.brevo.com/v3/contacts"


def flagged_literal_url(api_key: str):
    # ruleid: brevo-api-calls-go-through-egress
    return requests.get("https://api.brevo.com/v3/contacts", headers={"api-key": api_key})


def flagged_f_string_url(api_key: str, list_id: int):
    # ruleid: brevo-api-calls-go-through-egress
    return requests.get(f"https://api.brevo.com/v3/contacts/lists/{list_id}", headers={"api-key": api_key})


def flagged_url_keyword(api_key: str):
    # ruleid: brevo-api-calls-go-through-egress
    return requests.get(url="https://api.brevo.com/v3/account", headers={"api-key": api_key})


def flagged_generic_request(method: str):
    # ruleid: brevo-api-calls-go-through-egress
    return requests.request(method, "https://api.brevo.com/v3/account")


def flagged_url_in_variable(api_key: str):
    url = "https://api.brevo.com/v3/contacts"
    # ruleid: brevo-api-calls-go-through-egress-wide
    return requests.get(url, headers={"api-key": api_key})


def flagged_url_built_at_run_time(path: str):
    url = f"{BREVO_API}{path}"
    # ruleid: brevo-api-calls-go-through-egress-wide
    return requests.get(url)


def flagged_concatenation_in_steps(path: str):
    base = BREVO_API + "/smtp"
    # ruleid: brevo-api-calls-go-through-egress-wide
    return httpx.get(base + path)


def flagged_host_joined_with_run_time_values(version: str, path: str):
    base = f"https://api.brevo.com/{version}"
    # ruleid: brevo-api-calls-go-through-egress-wide
    return requests.get(base + path)


def flagged_module_constant():
    # ruleid: brevo-api-calls-go-through-egress-wide
    return requests.get(BREVO_CONTACTS_URL)


def flagged_constant_concatenation(path: str):
    # ruleid: brevo-api-calls-go-through-egress-wide
    return requests.get(BREVO_API + path)


def flagged_f_string_with_constant(list_id: int):
    # ruleid: brevo-api-calls-go-through-egress-wide
    return requests.get(f"{BREVO_API}/contacts/lists/{list_id}")


def flagged_url_keyword_in_variable():
    url = "https://api.brevo.com/v3/contacts"
    # ruleid: brevo-api-calls-go-through-egress-wide
    return requests.post(url=url, json={})


def flagged_session_request_method_first():
    session = requests.Session()
    # ruleid: brevo-api-calls-go-through-egress-wide
    return session.request("GET", BREVO_CONTACTS_URL)


def flagged_session_request_url_keyword():
    session = requests.Session()
    # ruleid: brevo-api-calls-go-through-egress-wide
    return session.request(method="GET", url=BREVO_CONTACTS_URL)


def flagged_session_passed_in(session: requests.Session):
    # ruleid: brevo-api-calls-go-through-egress-wide
    return session.get(BREVO_CONTACTS_URL)


def flagged_session_context_manager():
    with requests.Session() as session:
        # ruleid: brevo-api-calls-go-through-egress-wide
        return session.get(BREVO_CONTACTS_URL)


def flagged_httpx_module_call():
    # ruleid: brevo-api-calls-go-through-egress-wide
    return httpx.get("https://api.brevo.com/v3/account")


def flagged_httpx_client():
    # ruleid: brevo-api-calls-go-through-egress-wide
    return httpx.Client().get(BREVO_CONTACTS_URL)


async def flagged_httpx_async_client():
    async with httpx.AsyncClient() as client:
        # ruleid: brevo-api-calls-go-through-egress-wide
        return await client.get(BREVO_CONTACTS_URL)


async def flagged_aiohttp():
    async with aiohttp.ClientSession() as session:
        # ruleid: brevo-api-calls-go-through-egress-wide
        return await session.get(BREVO_CONTACTS_URL)


async def flagged_aiohttp_module_request():
    # ruleid: brevo-api-calls-go-through-egress-wide
    return aiohttp.request("GET", BREVO_CONTACTS_URL)


def flagged_urlopen():
    # ruleid: brevo-api-calls-go-through-egress-wide
    return urllib.request.urlopen("https://api.brevo.com/v3/account")


def flagged_urlopen_request():
    # ruleid: brevo-api-calls-go-through-egress-wide
    return urlopen(urllib.request.Request(BREVO_CONTACTS_URL))


def ok_through_transport(api_key: str):
    # ok: brevo-api-calls-go-through-egress, brevo-api-calls-go-through-egress-wide
    return brevo_request("GET", "/contacts", api_key=api_key, source="test", timeout=10)


def ok_url_helpers(adapter):
    # ok: brevo-api-calls-go-through-egress-wide
    httpx.URL(BREVO_CONTACTS_URL)
    session = requests.Session()
    # ok: brevo-api-calls-go-through-egress-wide
    session.mount(BREVO_CONTACTS_URL, adapter)


def ok_other_host(headers: dict[str, str]):
    url = "https://example.com/v3/contacts"
    # ok: brevo-api-calls-go-through-egress, brevo-api-calls-go-through-egress-wide
    requests.get(url)
    # ok: brevo-api-calls-go-through-egress-wide
    headers.get("api-key")
    # ok: brevo-api-calls-go-through-egress, brevo-api-calls-go-through-egress-wide
    return requests.get("https://example.com/v3/contacts")
