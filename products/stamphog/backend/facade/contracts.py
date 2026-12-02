"""
Contract types for stamphog.

Frozen dataclasses that define what this product exposes.
No Django imports. Used by facade as inputs/outputs.

Uses ``pydantic.dataclasses.dataclass`` rather than the stdlib
variant — same syntax, same ``is_dataclass()`` compatibility (so
``DataclassSerializer`` keeps working), but with runtime type
validation on construction.
"""

from datetime import datetime
from uuid import UUID

from pydantic import Field
from pydantic.dataclasses import dataclass

from posthog.dataclasses import frozen

from .enums import (
    BroadcastRequestDeliveryKind,
    BroadcastRequestSource,
    BroadcastRequestStatus,
    ChannelResolutionSource,
    DigestRunStatus,
    LlmSkipReason,
    OwnerKind,
    PinReason,
    ReviewRequestRefusal,
    ReviewRunStatus,
    ReviewTrigger,
    ReviewVerdict,
    RoutingMode,
    RoutingOwnerOutcome,
    RoutingOwnerReason,
    RoutingScope,
    RoutingStatus,
)


@dataclass(frozen=True)
class RepoConfigDTO:
    """A repository stamphog is configured to review for a team."""

    id: UUID
    team_id: int
    provider: str
    repository: str
    enabled: bool
    installation_id: str
    digest_enabled: bool = False
    review_mode: str = ""
    trigger_label: str = ""
    routing_mode: str = ""
    routing_fork_labels: dict[str, str] = Field(default_factory=dict)
    review_on_clean_external_review: bool = False
    broadcast_enabled: bool | None = None
    broadcast_slack_channel_id: str = ""
    broadcast_slack_channel_name: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class ProjectSettingsDTO:
    """Stamphog settings for every repository of a project. The defaults when nobody saved any."""

    team_id: int
    broadcast_enabled: bool = False
    broadcast_slack_channel_id: str = ""
    broadcast_slack_channel_name: str = ""
    updated_at: datetime | None = None


@dataclass(frozen=True)
class AvailableRepositoriesDTO:
    """Repositories a team can add from its connected installations, one page of them."""

    repositories: list[str]
    # Every addable repository that matches the search, not only the ones on this page.
    total_count: int
    # False means nobody on the team connected GitHub yet, so nothing can be added.
    has_installation: bool


@dataclass(frozen=True)
class AddRepositoryResultDTO:
    """The repo config an add turned on, and whether the add created it."""

    config: RepoConfigDTO
    # False when the team already had a row for the repository and the add turned it on.
    created: bool


@dataclass(frozen=True)
class PullRequestRoutingDTO:
    """The latest reviewer routing record of a pull request: its phase, never its plan."""

    status: RoutingStatus
    head_sha: str
    mode: RoutingMode
    trigger: str
    scope: RoutingScope | None = None
    # A claim this old may be taken over, which does not prove that its task died.
    claim_expired: bool = False
    waiting_since: datetime | None = None
    claimed_at: datetime | None = None
    routed_at: datetime | None = None
    full_routed_head: str = ""
    pinned_routed_head: str = ""


@dataclass(frozen=True)
class BroadcastRequestDeliveryDTO:
    """Where a broadcast request was posted."""

    kind: BroadcastRequestDeliveryKind
    url: str | None


@dataclass(frozen=True)
class BroadcastRequestDTO:
    """A request for a person to review a pull request when stamphog does not approve it."""

    id: UUID
    status: BroadcastRequestStatus
    head_sha: str
    requested_via: BroadcastRequestSource
    note: str = ""
    # Display names of the people who said they will look, in the order they said it.
    looking: list[str] = Field(default_factory=list)
    approved_by_login: str = ""
    deliveries: list[BroadcastRequestDeliveryDTO] = Field(default_factory=list)
    # How many cards the requester caused in the 7 days up to this request's card, that card included.
    requester_card_count: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class PullRequestDTO:
    """A pull request stamphog knows about, including merge state once it merges."""

    id: UUID
    team_id: int
    repo_config_id: UUID
    repository: str
    pr_number: int
    pr_url: str
    title: str
    author_login: str
    head_branch: str
    body_excerpt: str
    additions: int
    deletions: int
    changed_files: int
    merge_commit_sha: str = ""
    merged_at: datetime | None = None
    posted_comment_id: int | None = None
    routing_mode: RoutingMode = RoutingMode.OFF
    routing: PullRequestRoutingDTO | None = None
    # The newest Broadcast request of the pull request, None when nobody asked or the read did not load it.
    broadcast_request: BroadcastRequestDTO | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class DigestRunDTO:
    """One posted (or attempted) daily digest: one audience, one destination, one day."""

    id: UUID
    team_id: int
    audience_key: str
    slack_channel_id: str
    slack_channel_name: str
    resolution_source: ChannelResolutionSource
    status: DigestRunStatus
    pr_count: int
    summary: dict = Field(default_factory=dict)
    slack_message_ts: str = ""
    error: str = ""
    created_at: datetime | None = None
    posted_at: datetime | None = None


# The keys of ReviewRun.output the API returns. The rest of the blob holds the PR payload, patches,
# policy files and reviewer stdout, which the API must not expose and a list page must not load.
REVIEW_RUN_OUTPUT_SUMMARY_KEYS = ("stamphog_version", "reviewer_exit_code")


@dataclass(frozen=True)
class ReviewRunDTO:
    """A single stamphog review attempt against a pull request."""

    id: UUID
    team_id: int
    pull_request_id: UUID
    # Convenience PR context sourced via the pull_request FK.
    repository: str
    pr_number: int
    pr_url: str
    head_branch: str
    head_sha: str
    status: ReviewRunStatus
    verdict: ReviewVerdict
    # Why stamphog looked at this PR at all. Derived rather than stored — see the facade's
    # trigger helpers, which own both the derivation and the matching filter.
    trigger: ReviewTrigger
    title: str = ""
    author_login: str = ""
    delivery_id: str | None = None
    gate_result: dict | None = None
    output: dict = Field(default_factory=dict)
    error: str = ""
    posted_review_id: int | None = None
    verdict_posted_at: datetime | None = None
    approval_dismissed_at: datetime | None = None
    broadcast_request: BroadcastRequestDTO | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    completed_at: datetime | None = None


@dataclass(frozen=True)
class RoutingPinDTO:
    """A changed path that pinned an owner, so the cut step could not remove them."""

    reason: PinReason
    path: str


@dataclass(frozen=True)
class RoutingFileDTO:
    """A changed file that one owner owns, as GitHub listed it when the run made its requests."""

    path: str
    previous_path: str | None = None
    status: str = ""
    additions: int = 0
    deletions: int = 0
    owners_source: str | None = None


@dataclass(frozen=True)
class RoutingRunOwnerDTO:
    """What one reviewer routing run did with one owner of the changed code, and why."""

    owner: str
    kind: OwnerKind
    outcome: RoutingOwnerOutcome
    reason: RoutingOwnerReason
    model_reason: str = ""
    pins: list[RoutingPinDTO] = Field(default_factory=list)
    files: list[RoutingFileDTO] = Field(default_factory=list)
    lines: int = 0
    file_count: int = 0
    # The reviewer's clause about this owner's part, when its change summary has one.
    summary: str | None = None


@dataclass(frozen=True)
class RoutingPullRequestDTO:
    """The pull request a routing run routed, as stamphog last saw it rather than as it was at the run."""

    title: str
    author: str
    url: str
    merged_at: datetime | None = None
    # Stamphog stores the size only when it records the merge, so these are None until the pull request merges.
    additions: int | None = None
    deletions: int | None = None
    changed_files: int | None = None
    # The reviewer's sentence about the whole change, from the newest completed review that wrote one.
    summary: str | None = None
    # Whether a standing stamphog approval covers the head that routing last decided on.
    auto_approved: bool = False


@dataclass(frozen=True)
class RoutingRunDTO:
    """One reviewer routing run that made its GitHub writes, with its decision for every owner."""

    id: UUID
    team_id: int
    repository: str
    pr_number: int
    pull_request: RoutingPullRequestDTO
    head_sha: str
    mode: RoutingMode
    trigger: str
    scope: RoutingScope
    fork: bool = False
    llm_skipped: LlmSkipReason | None = None
    model: str = ""
    files_truncated: bool = False
    additions_resolved: bool = True
    owners_sha: str = ""
    owners: list[RoutingRunOwnerDTO] = Field(default_factory=list)
    created_at: datetime | None = None


@dataclass(frozen=True)
class RoutingOwnerCountDTO:
    """An owner that routing runs decided about, with how many pull requests they touched."""

    owner: str
    kind: OwnerKind
    pr_count: int


@dataclass(frozen=True)
class ReviewRequestResultDTO:
    """The run a manual review request points at, and whether the request created it."""

    run: ReviewRunDTO
    # False when a live or delivered run already covered the PR's current head.
    created: bool
    # Set only when the request asked for people to review. It can be a request that already existed.
    broadcast_request: BroadcastRequestDTO | None = None
    # The Slack channel name the repository sends Broadcast requests to, without the '#'. Blank when unknown.
    broadcast_request_channel_name: str = ""
    broadcast_request_created: bool = False
    # True when the request is open with no posted card and the card cannot go out: the team has no Slack
    # integration, or Slack refused the post.
    broadcast_request_card_blocked: bool = False
    # The requester's weekly card count that the card on its way will show. Set only when this request created
    # ``broadcast_request`` and the card is on its way, so it is always the count of the person who asked.
    broadcast_request_card_count: int | None = None


@dataclass(frozen=True)
class ReviewReasoningDTO:
    """The reviewer's reasoning for one run, all None until the reviewer has run."""

    reasoning: str | None = None
    showstoppers: list[str] | None = None
    review_body: str | None = None
    change_summary: str | None = None


@frozen
class ApprovalGateCheck:
    """What stamphog's deterministic gates decide for one PR head, outside any review run."""

    # A size, restricted-path (deny-list) or tier gate refuses this head, and the engine pre-check is final.
    needs_human: bool
    # The engine gate names that failed among "size", "deny-list" and "tier", in engine order.
    # Empty when needs_human is False.
    failed_gates: tuple[str, ...]


class ReviewRequestRefusedError(Exception):
    """A manual review request did not queue a run. ``message`` is written for the requester."""

    def __init__(self, refusal: ReviewRequestRefusal, message: str) -> None:
        super().__init__(message)
        self.refusal = refusal
        self.message = message


class BroadcastChannelRequiredError(Exception):
    """Broadcast would be on with no Slack channel to post to."""


class RepoAlreadyClaimedError(Exception):
    """Another team already owns this repository under this GitHub installation."""


class RepositoryNotInstalledError(Exception):
    """The repository is in none of the team's installation snapshots, so it cannot be added."""


class StamphogGitHubError(Exception):
    """A Stamphog GitHub API call failed for a non-rate-limit reason (auth failure, unexpected status,
    malformed response). Rate limits raise ``GitHubRateLimitError`` from the egress layer instead."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
