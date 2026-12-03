from collections.abc import Callable
from uuid import UUID

from posthog.dataclasses import frozen
from posthog.utils import absolute_uri

from products.messaging.backend.facade.contracts import RefusalExplanation

SUPPRESSION_DOCS = "https://posthog.com/docs/workflows/email/suppression"
ERRORS_DOCS = "https://posthog.com/docs/workflows/transactional/retries-and-errors#what-to-retry"
TEMPLATES_DOCS = "https://posthog.com/docs/workflows/transactional/templates#use-an-existing-template"
DOMAIN_DOCS = "https://posthog.com/docs/workflows/domain"
TEST_SENDER_DOCS = "https://posthog.com/docs/workflows/email/test-sender"
SAME_SEND_FAILS_AGAIN = "Sending the same email again without a change fails the same way."


@frozen
class RefusalPages:
    team_id: int
    hog_flow_id: UUID
    setup_url: Callable[[], str]


def recipient_suppressed(team_id: int) -> RefusalExplanation:
    return RefusalExplanation(
        why="An earlier email to this address hard-bounced, or it was added to the suppression list as a bounce. "
        "PostHog doesn't send transactional email to such an address, because it would bounce again and hurt your "
        "sending reputation.",
        fix="Ask the recipient for an address that works, or check this one for a typo. If the address accepts "
        f"email again, remove it from the suppression list at {absolute_uri(f'/project/{team_id}/transactional/suppression')}. "
        f"{SAME_SEND_FAILS_AGAIN}",
        docs_url=SUPPRESSION_DOCS,
    )


def recipient_unreachable() -> RefusalExplanation:
    return RefusalExplanation(
        why="PostHog checks each address before it sends, and this one can't receive the email: it isn't a valid "
        "address, its domain has no mail servers, or PostHog doesn't deliver to its domain.",
        fix="Check each address of the email for a typo, such as in its domain, and send it again with the corrected "
        f"address. If the address is right, send to an address at another domain. {SAME_SEND_FAILS_AGAIN}",
        docs_url=ERRORS_DOCS,
    )


def _restore_archived(team_id: int) -> str:
    return f"If it's archived, restore it first from {absolute_uri(f'/project/{team_id}/workflows?status=archived')}."


CODE_SEND_NEW_KEY = (
    "For an email sent without a saved template, send it under a new `template_key` instead, which gets a new workflow."
)


def workflow_off(team_id: int, hog_flow_id: UUID) -> RefusalExplanation:
    return RefusalExplanation(
        why="PostHog sends a transactional email only while its workflow is enabled, and this email's workflow is "
        "turned off or archived.",
        fix=f"Open the workflow at {absolute_uri(f'/project/{team_id}/workflows/{hog_flow_id}/workflow')} and enable "
        f"it. {_restore_archived(team_id)} {CODE_SEND_NEW_KEY} Then send the email again.",
        docs_url=ERRORS_DOCS,
    )


def workflow_refused(team_id: int, hog_flow_id: UUID) -> RefusalExplanation:
    return RefusalExplanation(
        why="PostHog sends a transactional email only through an enabled workflow that starts from an API trigger. "
        "This email's workflow is turned off, archived or deleted, or its trigger changed.",
        fix=f"Open the workflow at {absolute_uri(f'/project/{team_id}/workflows/{hog_flow_id}/workflow')}. If its "
        "trigger changed, fix that before you enable it: copy any unpublished edits, because a restore replaces "
        "the current draft, then restore the last version with the API trigger from the workflow's History tab, "
        "redo the changes made since that version, and publish it. If it's turned off, enable it. "
        f"{_restore_archived(team_id)} If it was deleted, make the email's template transactional again. "
        f"{CODE_SEND_NEW_KEY} Then send the email again.",
        docs_url=ERRORS_DOCS,
    )


def workflow_deleted() -> RefusalExplanation:
    return RefusalExplanation(
        why="This email's workflow was deleted, so PostHog has no workflow to send it through.",
        fix="Make the email's template transactional again, such as with its `make_transactional` API action, then "
        "send the email again.",
        docs_url=TEMPLATES_DOCS,
    )


def no_verified_sender(setup_url: str) -> RefusalExplanation:
    return RefusalExplanation(
        why="PostHog sends email only from a sender on a verified domain, and this email has no verified sender: "
        "the project has none, or its default sender isn't verified.",
        fix=f"Verify a sending domain at {setup_url}, or set `from` to an address on a domain this project has "
        "verified. Then send the email again.",
        docs_url=DOMAIN_DOCS,
    )


def unverified_sender_address(team_id: int, address: str) -> RefusalExplanation:
    return RefusalExplanation(
        why=f"PostHog sends email only from a domain this project has verified, and `{address}` isn't on one.",
        fix=f"Send from an address on a verified domain, or add the domain of `{address}` and verify it at "
        f"{absolute_uri(f'/project/{team_id}/workflows/channels/email/new')}. Then send the email again.",
        docs_url=DOMAIN_DOCS,
    )


def sandbox_recipient_not_member(team_id: int, setup_url: str) -> RefusalExplanation:
    return RefusalExplanation(
        why="This project has no verified sending domain, so its email goes out from the PostHog test sender. The "
        "test sender only sends to the verified sign-in address of an active member of your organization.",
        fix=f"Verify a sending domain at {setup_url} to send to anyone. Until then, send to a member's verified "
        "sign-in address. To add this address as a member, invite it at "
        f"{absolute_uri(f'/project/{team_id}/settings/organization-members')}, then send again once the person has "
        "joined and verified their email.",
        docs_url=TEST_SENDER_DOCS,
    )


PIPELINE_EXPLANATIONS: dict[str, Callable[[RefusalPages], RefusalExplanation]] = {
    "recipient_suppressed": lambda pages: recipient_suppressed(pages.team_id),
    "recipient_unreachable": lambda pages: recipient_unreachable(),
    "not_sendable": lambda pages: workflow_refused(pages.team_id, pages.hog_flow_id),
    "sandbox_recipient_not_member": lambda pages: sandbox_recipient_not_member(pages.team_id, pages.setup_url()),
}
