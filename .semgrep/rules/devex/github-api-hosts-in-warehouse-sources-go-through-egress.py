import requests

from posthog.egress.github.transport import github_request

# ruleid: github-api-hosts-in-warehouse-sources-go-through-egress
GITHUB_BASE_URL = "https://api.github.com"


def flagged_raw_call(repo: str):
    # ruleid: github-api-hosts-in-warehouse-sources-go-through-egress
    return requests.get(f"https://api.github.com/repos/{repo}")


def flagged_userinfo():
    # ruleid: github-api-hosts-in-warehouse-sources-go-through-egress
    return requests.get("https://user:pass@api.github.com/user")


def ok_through_the_domain(repo: str):
    # ok: github-api-hosts-in-warehouse-sources-go-through-egress
    return github_request("GET", f"/repos/{repo}", source="warehouse", priority=None)


def ok_other_vendor():
    # ok: github-api-hosts-in-warehouse-sources-go-through-egress
    return requests.get("https://api.notion.com/v1/search")


def ok_lookalike():
    # ok: github-api-hosts-in-warehouse-sources-go-through-egress
    return requests.get("https://api.github.com.example.org/user")
