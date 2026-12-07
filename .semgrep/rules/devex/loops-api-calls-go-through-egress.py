# ruff: noqa: F841
import httpx
import requests

from posthog.egress.loops import loops_request


def flagged_literal_url(api_key: str):
    # ruleid: loops-api-calls-go-through-egress
    return requests.get("https://app.loops.so/api/v1/lists", headers={"Authorization": f"Bearer {api_key}"})


def flagged_f_string(api_key: str, message_id: str):
    # ruleid: loops-api-calls-go-through-egress
    return httpx.get(f"https://app.loops.so/api/v1/email-messages/{message_id}")


def ok_through_transport(api_key: str):
    # ok: loops-api-calls-go-through-egress
    return loops_request("GET", "/v1/lists", api_key=api_key, source="test", timeout=10)


def ok_other_host():
    # ok: loops-api-calls-go-through-egress
    return requests.get("https://example.com/api/v1/lists")
