# ruff: noqa: F841
import aiohttp
import httpx
import requests
import urllib.request

from posthog.egress.limiter.policies import Priority
from posthog.egress.notion.transport import notion_request

# ruleid: notion-api-calls-go-through-egress-wide
NOTION_SEARCH = "https://api.notion.com/v1/search"
# ruleid: notion-api-calls-go-through-egress-wide
NOTION_API_URL = "https://api.notion.com"


def flagged_literal_url(token: str):
    # ruleid: notion-api-calls-go-through-egress
    return requests.post("https://api.notion.com/v1/search", headers={"Authorization": f"Bearer {token}"})


def flagged_fstring_url(page_id: str):
    # ruleid: notion-api-calls-go-through-egress
    return requests.request("GET", f"https://api.notion.com/v1/blocks/{page_id}/children")


def flagged_keyword_url(token: str):
    # ruleid: notion-api-calls-go-through-egress
    return requests.get(url="https://api.notion.com/v1/users/me", headers={"Authorization": f"Bearer {token}"})


def flagged_keyword_url_request():
    # ruleid: notion-api-calls-go-through-egress
    return requests.request(method="GET", url="https://api.notion.com/v1/users/me")


def ok_keyword_other_host():
    # ok: notion-api-calls-go-through-egress
    return requests.get(url="https://www.notion.so/help")


def ok_through_transport(token: str):
    # ok: notion-api-calls-go-through-egress
    return notion_request(
        "POST",
        "/v1/search",
        token=token,
        notion_version="2026-03-11",
        source="test",
        priority=Priority.BATCH,
        timeout=30,
    )


def ok_other_host():
    # ok: notion-api-calls-go-through-egress
    return requests.get("https://www.notion.so/help")


def flagged_session(page_id: str):
    session = requests.Session()
    # ruleid: notion-api-calls-go-through-egress-wide
    return session.get(f"https://api.notion.com/v1/blocks/{page_id}/children")


def flagged_session_request(path: str):
    with requests.Session() as session:
        # ruleid: notion-api-calls-go-through-egress-wide
        return session.request("GET", "https://api.notion.com" + path)


def flagged_session_keyword_url():
    session = requests.Session()
    # ruleid: notion-api-calls-go-through-egress-wide
    return session.get(url="https://api.notion.com/v1/users/me")


def flagged_httpx_keyword_url():
    # ruleid: notion-api-calls-go-through-egress-wide
    return httpx.post(url="https://api.notion.com/v1/search")


def flagged_httpx():
    # ruleid: notion-api-calls-go-through-egress-wide
    return httpx.post("https://api.notion.com/v1/search")


async def flagged_aiohttp():
    async with aiohttp.ClientSession() as session:
        # ruleid: notion-api-calls-go-through-egress-wide
        return await session.post("https://api.notion.com/v1/search")


def flagged_urlopen():
    # ruleid: notion-api-calls-go-through-egress-wide
    return urllib.request.urlopen("https://api.notion.com/v1/users/me")


def ok_wide_other_host():
    # ok: notion-api-calls-go-through-egress-wide
    return httpx.get("https://www.notion.so/help")


def reported_at_the_constant():
    # ok: notion-api-calls-go-through-egress-wide
    return requests.post(NOTION_SEARCH)


class InstanceSessionClient:
    """The shape of a client that builds its session once and joins the host constant to each path."""

    def __init__(self, token: str):
        self._token = token
        self._session = requests.Session()

    def _request(self, method: str, path: str):
        headers = {"Authorization": f"Bearer {self._token}"}
        # ruleid: notion-api-calls-go-through-egress-wide
        return self._session.request(method, f"{NOTION_API_URL}{path}", headers=headers, timeout=30)
