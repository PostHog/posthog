# ruff: noqa: F841
import httpx
import requests

from posthog.egress.braze import braze_request

# ruleid: braze-api-calls-go-through-egress-wide
BRAZE_US_01 = "https://rest.iad-01.braze.com"
# ruleid: braze-api-calls-go-through-egress-wide
BRAZE_EU_01 = "https://rest.fra-01.braze.eu/segments/list"


def flagged_literal_url(key: str):
    # ruleid: braze-api-calls-go-through-egress
    return requests.get("https://rest.iad-01.braze.com/segments/list", headers={"Authorization": f"Bearer {key}"})


def flagged_fstring_url(instance: str):
    # ruleid: braze-api-calls-go-through-egress
    return requests.request("POST", f"https://rest.{instance}.braze.com/users/export/ids")


def flagged_fstring_constant(instance: str):
    # ruleid: braze-api-calls-go-through-egress-wide
    base = f"https://rest.{instance}.braze.com"
    return base


def flagged_fstring_httpx(INSTANCE: str):
    # ruleid: braze-api-calls-go-through-egress-wide
    return httpx.get(f"https://rest.{INSTANCE.lower()}.braze.eu/segments/list")


def flagged_fstring_uppercase_name(REGION: str):
    # ruleid: braze-api-calls-go-through-egress
    return requests.get(f"https://rest.{REGION}.braze.com/segments/list")


def flagged_keyword_url():
    # ruleid: braze-api-calls-go-through-egress
    return requests.get(url="https://rest.fra-02.braze.eu/email/hard_bounces")


def flagged_httpx():
    # ruleid: braze-api-calls-go-through-egress-wide
    return httpx.get("https://rest.us-10.braze.com/templates/email/list")


def flagged_session():
    session = requests.Session()
    # ruleid: braze-api-calls-go-through-egress-wide
    return session.get("https://rest.au-01.braze.com/content_blocks/list")


def ok_other_host():
    # ok: braze-api-calls-go-through-egress
    return requests.get("https://www.braze.com/docs/api/basics/")


def ok_through_transport(key: str):
    # ok: braze-api-calls-go-through-egress
    return braze_request("GET", "/segments/list", instance="US-01", api_key=key, source="test", timeout=30)


def reported_at_the_constant():
    # ok: braze-api-calls-go-through-egress-wide
    return requests.get(BRAZE_US_01)
