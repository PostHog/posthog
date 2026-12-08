# ruff: noqa: F841
import urllib.request

import aiohttp
import httpx
import requests

from posthog.egress.github.transport import github_request
from posthog.egress.limiter.policies import Priority
from posthog.egress.notion.transport import notion_request
from posthog.egress.vercel.transport import vercel_request

# ruleid: vendor-api-hosts-go-through-egress
NOTION_PAGES_URL = "https://api.notion.com/v1/pages"


def flagged_literal(token: str):
    # ruleid: vendor-api-hosts-go-through-egress
    return requests.post("https://slack.com/api/chat.postMessage", data={"token": token})


def flagged_f_string(page_id: str):
    # ruleid: vendor-api-hosts-go-through-egress
    return requests.get(f"https://api.notion.com/v1/pages/{page_id}")


def flagged_prepared_request():
    # ruleid: vendor-api-hosts-go-through-egress
    request = requests.Request("POST", "https://api.firecrawl.dev/v2/scrape")
    return requests.Session().send(request.prepare())


def flagged_httpx():
    # ruleid: vendor-api-hosts-go-through-egress
    return httpx.get("https://api.vercel.com/v1/installations/icfg_example")


async def flagged_aiohttp():
    async with aiohttp.ClientSession() as session:
        # ruleid: vendor-api-hosts-go-through-egress
        return await session.post("https://api.harmonic.ai/graphql")


def flagged_urllib():
    # ruleid: vendor-api-hosts-go-through-egress
    return urllib.request.urlopen("https://api.pwnedpasswords.com/range/21BD1")


def flagged_upper_case_host():
    # ruleid: vendor-api-hosts-go-through-egress
    return requests.get("HTTPS://API.TYPESAFE.AI/v1/systemone")


def flagged_url_inside_text():
    # ruleid: vendor-api-hosts-go-through-egress
    return f"Calendar events live at https://www.googleapis.com/calendar/v3/calendars/{id}/events"


def flagged_github_api(repository: str):
    # ruleid: vendor-api-hosts-go-through-egress
    return requests.get(f"https://api.github.com/repos/{repository}/pulls")


def flagged_github_uploads(release_id: int):
    # ruleid: vendor-api-hosts-go-through-egress
    return requests.post(f"https://uploads.github.com/repos/o/r/releases/{release_id}/assets")


def ok_github_through_domain(repository: str):
    # ok: vendor-api-hosts-go-through-egress
    return github_request("GET", f"/repos/{repository}/pulls", source="test", priority=Priority.NORMAL)


def ok_github_web_and_raw_hosts():
    # ok: vendor-api-hosts-go-through-egress
    web = "https://github.com/PostHog/posthog/pull/1"
    # ok: vendor-api-hosts-go-through-egress
    raw = "https://raw.githubusercontent.com/PostHog/posthog/HEAD/README.md"
    return web, raw


def ok_through_domain(page_id: str):
    # ok: vendor-api-hosts-go-through-egress
    return notion_request("GET", f"/v1/pages/{page_id}", source="test", token="token")


def ok_domain_path(installation_id: str):
    # ok: vendor-api-hosts-go-through-egress
    return vercel_request("GET", f"/v1/installations/{installation_id}", source="test", installation_id=installation_id)


def ok_docs_subdomain():
    # ok: vendor-api-hosts-go-through-egress
    return "https://developers.notion.com/reference/request-limits"


def ok_other_vendor_path():
    # ok: vendor-api-hosts-go-through-egress
    return "https://www.googleapis.com/oauth2/v3/userinfo"


def ok_incoming_webhook():
    # ok: vendor-api-hosts-go-through-egress
    return requests.post("https://hooks.slack.com/services/example")


def ok_host_outside_the_list():
    # ok: vendor-api-hosts-go-through-egress
    return requests.get("https://api.example.com/v1/items")


def ok_lookalike_hosts():
    # ok: vendor-api-hosts-go-through-egress
    lookalike_host = "https://api.notion.com.example.org/v1/pages"
    # ok: vendor-api-hosts-go-through-egress
    lookalike_path = "https://slack.com/apiary"
    # ok: vendor-api-hosts-go-through-egress
    lookalike_github = "https://api.github.com.example.org/repos"
    return lookalike_host, lookalike_path, lookalike_github


def flagged_loops_api(api_key: str):
    # ruleid: vendor-api-hosts-go-through-egress
    return requests.get("https://app.loops.so/api/v1/lists", headers={"Authorization": f"Bearer {api_key}"})


def ok_loops_web_app():
    # ok: vendor-api-hosts-go-through-egress
    app_page = "https://app.loops.so/settings"
    # ok: vendor-api-hosts-go-through-egress
    lookalike_path = "https://app.loops.so/apiary"
    return app_page, lookalike_path


def flagged_host_boundaries(path: str):
    # ruleid: vendor-api-hosts-go-through-egress
    bare_path_prefix = "https://slack.com/api"
    # ruleid: vendor-api-hosts-go-through-egress
    with_port = "https://api.notion.com:443/v1/pages"
    # ruleid: vendor-api-hosts-go-through-egress
    with_query = "https://api.vercel.com?teamId=team_1"
    # ruleid: vendor-api-hosts-go-through-egress
    joined_in_f_string = f"https://api.notion.com{path}"
    return bare_path_prefix, with_port, with_query, joined_in_f_string


def flagged_userinfo_before_the_host():
    # ruleid: vendor-api-hosts-go-through-egress
    github_with_userinfo = "https://user:pass@api.github.com/user"
    # ok: vendor-api-hosts-go-through-egress
    lookalike_with_userinfo = "https://api.github.com@evil.example.com/user"
    return None


def flagged_absolute_fqdn_with_a_trailing_dot():
    # ruleid: vendor-api-hosts-go-through-egress
    notion_fqdn = "https://api.notion.com./v1/pages"
    # ruleid: vendor-api-hosts-go-through-egress
    slack_fqdn = "https://slack.com./api/chat.postMessage"
    return None


def flagged_explicit_port_before_a_path():
    # ruleid: vendor-api-hosts-go-through-egress
    slack_with_port = "https://slack.com:443/api/chat.postMessage"
    # ruleid: vendor-api-hosts-go-through-egress
    workos_with_port = "https://api.workos.com:443/radar/attempts"
    # ruleid: vendor-api-hosts-go-through-egress
    loops_with_port = "https://app.loops.so:443/api/v1/lists"
    return None


def flagged_scheme_from_a_variable(scheme: str):
    # ruleid: vendor-api-hosts-go-through-egress
    return requests.get(f"{scheme}://api.notion.com/v1/pages")


def ok_bare_host_without_a_scheme():
    # ok: vendor-api-hosts-go-through-egress
    return "api.notion.com"
