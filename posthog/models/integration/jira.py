"""Jira integration."""

import re
import time
from collections.abc import Sequence
from datetime import timedelta
from typing import Any, NoReturn

import requests
import structlog
from rest_framework.exceptions import ValidationError

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.integrations.contracts import IntegrationRecord

from . import common, model, oauth
from .assignees import MAX_ASSIGNEES, Assignee, AssigneeLookupFailed, ReconnectRequired

logger = structlog.get_logger(__name__)

OPENING_FENCE = re.compile(r"(?P<fence>`{3,})(?P<language>[^`]*)")
CLOSING_FENCE = re.compile(r"(?P<fence>`{3,})[ \t]*")
# A backtick ends the URL, so that the closing backtick of inline code stays outside the link.
URL = re.compile(r"https?://[^\s<>\"'`]+")
# Punctuation that usually ends the sentence around a URL rather than belonging to it. `*`, `_` and `~` close Markdown
# emphasis around a URL, and GitHub's autolinks leave them out for the same reason.
URL_TRAILING_PUNCTUATION = ".,;:!?*_~"


def trim_url(url: str) -> str:
    """Drops trailing punctuation, and a closing parenthesis that has no opening one in the URL.

    The descriptions are user input of any length, so the parentheses are counted once and the URL is cut once,
    keeping this linear like the fence handling.
    """
    unmatched_closing = url.count(")") - url.count("(")
    end = len(url)
    while end:
        last = url[end - 1]
        if last in URL_TRAILING_PUNCTUATION:
            end -= 1
        elif last == ")" and unmatched_closing > 0:
            unmatched_closing -= 1
            end -= 1
        else:
            break
    return url[:end]


def text_to_adf_nodes(text: str) -> list[dict[str, Any]]:
    """Splits text into ADF text nodes, giving each URL a link mark.

    Jira only turns URLs into links when someone types them in its editor, so a URL sent through the API as plain
    text stays plain text and can't be clicked.
    """
    nodes: list[dict[str, Any]] = []
    position = 0
    for match in URL.finditer(text):
        url = trim_url(match.group())
        if not url:
            continue
        start = match.start()
        if start > position:
            nodes.append({"type": "text", "text": text[position:start]})
        nodes.append({"type": "text", "text": url, "marks": [{"type": "link", "attrs": {"href": url}}]})
        position = start + len(url)
    if position < len(text):
        nodes.append({"type": "text", "text": text[position:]})
    return nodes


def description_to_adf(description: str) -> dict[str, Any]:
    """Markdown code fences become ADF code blocks, because Jira shows the backticks literally otherwise. URLs outside
    code blocks become links.

    The fences follow CommonMark, so Jira shows the same blocks that GitHub would: a closing fence is at least as
    long as its opening fence, and a fence without a closing line runs to the end. Each line is read once, so a
    description with many unclosed fences still converts in linear time.
    """
    content: list[dict[str, Any]] = []
    text_lines: list[str] = []
    code_lines: list[str] = []
    fence = ""
    language = ""

    def add_paragraph() -> None:
        text = "\n".join(text_lines).strip("\n")
        text_lines.clear()
        # Jira rejects an empty text node.
        if text.strip():
            content.append({"type": "paragraph", "content": text_to_adf_nodes(text)})

    def add_code_block(language: str) -> None:
        code_block: dict[str, Any] = {"type": "codeBlock", "content": []}
        if language:
            code_block["attrs"] = {"language": language}
        if code := "\n".join(code_lines):
            code_block["content"] = [{"type": "text", "text": code}]
        code_lines.clear()
        content.append(code_block)

    for line in description.split("\n"):
        if not fence:
            if opening := OPENING_FENCE.fullmatch(line):
                add_paragraph()
                fence, language = opening["fence"], opening["language"].strip()
            else:
                text_lines.append(line)
        elif (closing := CLOSING_FENCE.fullmatch(line)) and len(closing["fence"]) >= len(fence):
            add_code_block(language)
            fence = ""
        else:
            code_lines.append(line)
    if fence:
        add_code_block(language)
    add_paragraph()

    return {"type": "doc", "version": 1, "content": content}


@frozen
class JiraIssueStatus:
    # The name the Jira site gave the status, such as "In review".
    name: str
    # Jira's category of the status: "new", "indeterminate" or "done".
    category_key: str


class JiraIntegration:
    integration: model.Integration

    def __init__(self, integration: IntegrationRecord) -> None:
        if integration.kind != "jira":
            raise Exception("JiraIntegration init called with Integration with wrong 'kind'")

        self.integration = model.integration_model(integration)

    def cloud_id(self) -> str | None:
        """Get the Atlassian cloud ID from the integration config"""
        return common.dot_get(self.integration.config, "cloud_id")

    def site_name(self) -> str | None:
        """Get the Jira site name from the integration config"""
        return common.dot_get(self.integration.config, "site_name")

    def site_url(self) -> str:
        """Get the Jira site URL from the integration config"""
        return common.dot_get(self.integration.config, "site_url", "")

    def access_token_expired(self, time_threshold: timedelta | None = None) -> bool:
        """Check if the Atlassian access token has expired or is close to expiring"""
        refresh_token = self.integration.sensitive_config.get("refresh_token")
        expires_in = self.integration.config.get("expires_in")
        refreshed_at = self.integration.config.get("refreshed_at")

        if not refresh_token:
            return False

        if not expires_in or not refreshed_at:
            return False

        # To be safe we refresh if it's halfway through the expiry
        time_threshold = time_threshold or timedelta(seconds=expires_in / 2)

        return time.time() > refreshed_at + expires_in - time_threshold.total_seconds()

    def refresh_access_token(self) -> None:
        """Refresh the Atlassian access token using the refresh token"""
        self.integration = model.integration_model(oauth.OauthIntegration(self.integration).refresh_access_token())

    def _ensure_token_valid(self) -> None:
        """Proactively refresh token if it's close to expiring to avoid intermittent 401s"""
        try:
            if self.access_token_expired():
                self.refresh_access_token()
        except Exception:
            logger.warning("JiraIntegration: token refresh pre-check failed", exc_info=True)

    def _raise_create_issue_error(self, response: requests.Response, response_body: Any) -> NoReturn:
        properties: dict[str, Any] = {
            "jira_status_code": response.status_code,
            "jira_response_content_type": response.headers.get("Content-Type"),
            "integration_id": self.integration.id,
            "team_id": self.integration.team_id,
        }
        if isinstance(response_body, dict):
            properties.update(
                {
                    "jira_error_messages": response_body.get("errorMessages"),
                    "jira_field_errors": response_body.get("errors"),
                    "jira_response_keys": list(response_body.keys()),
                }
            )

        capture_exception(Exception("Jira issue creation failed"), additional_properties=properties)
        raise ValidationError("Could not create the Jira issue. Check the project's issue settings and try again.")

    def list_projects(self) -> list[dict]:
        """List all Jira projects accessible to the user"""
        cloud_id = self.cloud_id()
        if not cloud_id:
            raise ValidationError("Jira integration missing cloud_id - the integration may not be properly configured")

        self._ensure_token_valid()

        response = requests.get(
            f"https://api.atlassian.com/ex/jira/{cloud_id}/rest/api/3/project/search",
            headers={
                "Authorization": f"Bearer {self.integration.sensitive_config['access_token']}",
                "Accept": "application/json",
            },
            timeout=10,
        )
        body = response.json()
        projects = body.get("values", [])
        return [{"id": p["id"], "key": p["key"], "name": p["name"]} for p in projects]

    def list_assignees(self, project_key: str, search: str = "") -> list[Assignee]:
        """Active users who can be assigned issues in the project, matching ``search``.

        Raises ReconnectRequired for a connection made before PostHog requested read:jira-user.
        """
        cloud_id = self.cloud_id()
        if not cloud_id:
            raise AssigneeLookupFailed("Jira integration missing cloud_id")

        self._ensure_token_valid()

        response = requests.get(
            f"https://api.atlassian.com/ex/jira/{cloud_id}/rest/api/3/user/assignable/search",
            params={
                "project": project_key,
                "maxResults": str(MAX_ASSIGNEES),
                **({"query": search.strip()} if search.strip() else {}),
            },
            headers={
                "Authorization": f"Bearer {self.integration.sensitive_config['access_token']}",
                "Accept": "application/json",
            },
            timeout=10,
        )
        # Jira answers 401 or 403 when the connection's grant lacks read:jira-user.
        if response.status_code in (401, 403):
            raise ReconnectRequired()
        if response.status_code != 200:
            raise AssigneeLookupFailed("Could not list the Jira project's assignable users")
        return [
            Assignee(id=user["accountId"], name=user.get("displayName") or user["accountId"])
            for user in response.json()
            if user.get("active", True)
        ]

    def create_issue(self, config: dict[str, str]) -> dict[str, str]:
        """Create a Jira issue and return the issue key"""
        cloud_id = self.cloud_id()
        if not cloud_id:
            raise ValidationError("Jira integration missing cloud_id - the integration may not be properly configured")

        self._ensure_token_valid()

        title = config.get("title")
        description = config.get("description")
        project_key = config.get("project_key")
        assignee = config.get("assignee")

        fields: dict[str, Any] = {
            "project": {"key": project_key},
            "summary": title,
            "description": description_to_adf(description or ""),
            "issuetype": {"name": "Task"},
        }
        if assignee:
            fields["assignee"] = {"accountId": assignee}
        payload = {"fields": fields}

        response = requests.post(
            f"https://api.atlassian.com/ex/jira/{cloud_id}/rest/api/3/issue",
            headers={
                "Authorization": f"Bearer {self.integration.sensitive_config['access_token']}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=10,
        )

        try:
            issue = response.json()
        except ValueError:
            issue = None

        if response.status_code != 201:
            self._raise_create_issue_error(response, issue)

        if not isinstance(issue, dict) or not issue.get("key"):
            self._raise_create_issue_error(response, issue)

        return {"key": issue["key"], "id": issue.get("id", "")}

    def close_issue(self, issue_key: str) -> None:
        """Transition an issue into a done status. Raises on failure.

        Jira has no generic "close" verb: an issue closes through a workflow transition, and both
        the transition names and ids differ per project. So read the available transitions and take
        the first one that lands in the "done" status category.
        """
        cloud_id = self.cloud_id()
        if not cloud_id:
            raise ValidationError("Jira integration missing cloud_id - the integration may not be properly configured")

        self._ensure_token_valid()

        headers = {
            "Authorization": f"Bearer {self.integration.sensitive_config['access_token']}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        url = f"https://api.atlassian.com/ex/jira/{cloud_id}/rest/api/3/issue/{issue_key}/transitions"

        response = requests.get(url, headers=headers, timeout=10)
        if response.status_code != 200:
            raise ValidationError(f"Failed to read Jira transitions (status {response.status_code})")

        transition_id = next(
            (
                transition["id"]
                for transition in response.json().get("transitions", []) or []
                if common.dot_get(transition, "to.statusCategory.key") == "done" and transition.get("id")
            ),
            None,
        )
        if transition_id is None:
            raise ValidationError(f"No done transition available for Jira issue {issue_key}")

        response = requests.post(url, headers=headers, json={"transition": {"id": transition_id}}, timeout=10)
        if response.status_code != 204:
            raise ValidationError(f"Failed to close Jira issue {issue_key} (status {response.status_code})")

    def issue_statuses(self, issue_keys: Sequence[str], *, timeout: float = 10) -> dict[str, JiraIssueStatus]:
        """The workflow status of each issue, keyed by the key that was asked for, read in one request.

        A key that Jira does not return is absent from the result: Jira has no such issue, the token cannot
        read it, or the issue moved to another project and answers under its new key. Raises ValidationError
        when the request fails.
        """
        # Jira rejects a bulk fetch of more than 100 issues.
        wanted = list(dict.fromkeys(issue_keys))[:100]
        if not wanted:
            return {}
        cloud_id = self.cloud_id()
        if not cloud_id:
            raise ValidationError("Jira integration missing cloud_id - the integration may not be properly configured")

        self._ensure_token_valid()

        response = requests.post(
            f"https://api.atlassian.com/ex/jira/{cloud_id}/rest/api/3/issue/bulkfetch",
            headers={
                "Authorization": f"Bearer {self.integration.sensitive_config['access_token']}",
                "Accept": "application/json",
            },
            json={"issueIdsOrKeys": wanted, "fields": ["status"]},
            timeout=timeout,
        )
        if response.status_code != 200:
            raise ValidationError(f"Failed to read Jira issue statuses (status {response.status_code})")
        body = response.json()
        issues = body.get("issues") if isinstance(body, dict) else None
        # Jira matches a key in any letter case and answers with its own spelling of it.
        asked_keys = {key.upper(): key for key in wanted}
        statuses: dict[str, JiraIssueStatus] = {}
        for issue in issues if isinstance(issues, list) else []:
            if not isinstance(issue, dict):
                continue
            key = asked_keys.get(str(issue.get("key")).upper())
            status = common.dot_get(issue, "fields.status")
            name = status.get("name") if isinstance(status, dict) else None
            category_key = common.dot_get(status, "statusCategory.key") if isinstance(status, dict) else None
            if key is not None and isinstance(name, str) and isinstance(category_key, str):
                statuses[key] = JiraIssueStatus(name=name, category_key=category_key)
        return statuses

    def search_issues(self, query: str, *, limit: int = 25) -> list[dict[str, Any]]:
        """Search existing Jira issues for the link-existing flow.

        Uses Jira's purpose-built issue picker endpoint, which matches on summary and
        issue key without us having to build (and escape) a JQL string from user input.
        """
        cloud_id = self.cloud_id()
        if not cloud_id:
            raise ValidationError("Jira integration missing cloud_id - the integration may not be properly configured")

        self._ensure_token_valid()

        response = requests.get(
            f"https://api.atlassian.com/ex/jira/{cloud_id}/rest/api/3/issue/picker",
            headers={
                "Authorization": f"Bearer {self.integration.sensitive_config['access_token']}",
                "Accept": "application/json",
            },
            # Without currentJQL the picker only returns history suggestions (issues the
            # user recently viewed); this constant JQL makes it search all accessible issues.
            params={"query": query, "currentJQL": "order by created DESC", "showSubTasks": "true"},
            timeout=10,
        )
        if response.status_code != 200:
            raise ValidationError(f"Failed to search Jira issues (status {response.status_code})")
        body = response.json()

        site_url = self.site_url()
        results: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        for section in body.get("sections", []) or []:
            for issue in section.get("issues", []) or []:
                key = issue.get("key")
                if not key or key in seen_keys:
                    continue
                seen_keys.add(key)
                results.append(
                    {
                        "id": str(issue.get("id", "")),
                        "title": issue.get("summaryText") or issue.get("summary") or key,
                        "url": f"{site_url}/browse/{key}" if site_url else "",
                        # Matches the shape JiraIntegration.create_issue stores.
                        "external_context": {"key": key, "id": str(issue.get("id", ""))},
                    }
                )
                if len(results) >= limit:
                    return results
        return results
