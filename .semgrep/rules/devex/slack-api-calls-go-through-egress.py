# ruff: noqa: F841
import slack_sdk
from slack_sdk import AsyncWebClient
from slack_sdk import WebClient
from slack_sdk import WebClient as AliasedWebClient

from posthog.egress.slack.client import SlackWebClient


def flagged_sdk_client(token: str):
    # ruleid: slack-api-calls-go-through-egress
    return WebClient(token=token)


def ok_egress_client(token: str):
    # ok: slack-api-calls-go-through-egress
    return SlackWebClient(token=token, source="test")


def flagged_aliased_sdk_client(token: str):
    # ruleid: slack-api-calls-go-through-egress-wide
    return AliasedWebClient(token=token)


def flagged_async_sdk_client(token: str):
    # ruleid: slack-api-calls-go-through-egress-wide
    return AsyncWebClient(token=token)


def flagged_module_sdk_client(token: str):
    # ruleid: slack-api-calls-go-through-egress-wide
    return slack_sdk.WebClient(token=token)


def ok_wide_egress_client(token: str):
    # ok: slack-api-calls-go-through-egress-wide
    return SlackWebClient(token=token, source="test")
