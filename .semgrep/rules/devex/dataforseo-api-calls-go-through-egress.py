# ruff: noqa: F841
import aiohttp
import httpx
import requests
import urllib.request

from posthog.egress.dataforseo.transport import dataforseo_request

# ruleid: dataforseo-api-calls-go-through-egress-wide
LIVE_ADVANCED = "https://api.dataforseo.com/v3/serp/google/ai_mode/live/advanced"
# ruleid: dataforseo-api-calls-go-through-egress-wide
DATAFORSEO_API_URL = "https://api.dataforseo.com"


def flagged_literal_url(task: dict):
    # ruleid: dataforseo-api-calls-go-through-egress
    return requests.post("https://api.dataforseo.com/v3/serp/google/ai_mode/live/advanced", json=[task])


def flagged_fstring_url(path: str):
    # ruleid: dataforseo-api-calls-go-through-egress
    return requests.request("POST", f"https://api.dataforseo.com/v3/{path}")


def flagged_mixed_case_host(task: dict):
    # ruleid: dataforseo-api-calls-go-through-egress
    return requests.post("https://API.DataForSEO.com/v3/serp/google/ai_mode/live/advanced", json=[task])


def flagged_keyword_url():
    # ruleid: dataforseo-api-calls-go-through-egress
    return requests.get(url="https://api.dataforseo.com/v3/appendix/user_data")


def ok_other_host():
    # ok: dataforseo-api-calls-go-through-egress
    return requests.get("https://docs.dataforseo.com/v3/auth/")


def ok_through_transport(task: dict):
    # ok: dataforseo-api-calls-go-through-egress
    return dataforseo_request(
        "POST",
        "/v3/serp/google/ai_mode/live/advanced",
        login="login",
        password="password",
        source="test",
        timeout=30,
        project_id="1",
        json_body=[task],
    )


def flagged_session(path: str):
    session = requests.Session()
    # ruleid: dataforseo-api-calls-go-through-egress-wide
    return session.post(f"https://api.dataforseo.com/v3/{path}")


def flagged_httpx():
    # ruleid: dataforseo-api-calls-go-through-egress-wide
    return httpx.post("https://api.dataforseo.com/v3/serp/google/ai_mode/live/advanced")


async def flagged_aiohttp():
    async with aiohttp.ClientSession() as session:
        # ruleid: dataforseo-api-calls-go-through-egress-wide
        return await session.post("https://api.dataforseo.com/v3/serp/google/ai_mode/live/advanced")


def flagged_mixed_case_httpx():
    # ruleid: dataforseo-api-calls-go-through-egress-wide
    return httpx.post("https://Api.DataForSEO.com/v3/serp/google/ai_mode/live/advanced")


def flagged_urlopen():
    # ruleid: dataforseo-api-calls-go-through-egress-wide
    return urllib.request.urlopen("https://api.dataforseo.com/v3/appendix/user_data")


def ok_wide_other_host():
    # ok: dataforseo-api-calls-go-through-egress-wide
    return httpx.get("https://docs.dataforseo.com/v3/auth/")


def reported_at_the_constant():
    # ok: dataforseo-api-calls-go-through-egress-wide
    return requests.post(LIVE_ADVANCED)
