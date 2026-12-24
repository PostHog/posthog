import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest

import httpx
import requests
from anthropic import Anthropic, APITimeoutError

from posthog.egress.github.transport import GitHubEgressBudgetExhausted
from posthog.egress.limiter.policies import Priority

from products.knowledge_writer.backend.facade.contracts import MergeCheckReport
from products.knowledge_writer.backend.facade.enums import DocsChangeKind
from products.knowledge_writer.backend.logic.pull_requests import LINK_BACK_START
from products.knowledge_writer.backend.settings import DocsSource
from products.knowledge_writer.merge_check.check import MergeNotConfirmed, MergeNotOnDefaultBranch, run_merge_check
from products.knowledge_writer.merge_check.deadline import CheckDeadline, CheckDeadlineExceeded
from products.knowledge_writer.merge_check.facts import (
    Audience,
    AudienceFact,
    ChangedPage,
    DocImpact,
    DocImpactFact,
    MergeFacts,
    ReleaseState,
    ReleaseStateFact,
    YesNoFact,
)
from products.knowledge_writer.merge_check.gather import DocsPage, docs_content_root
from products.knowledge_writer.merge_check.judge import (
    GATEWAY_LABELS_HEADER,
    JUDGE_INSTRUCTIONS,
    JudgeVerdict,
    judge_client,
    judge_merge,
)
from products.knowledge_writer.merge_check.sources import LandedChange, read_page_sources

COMPONENT_PATH = "products/feature_flags/frontend/FlagBanner.tsx"
DIFF_QUOTE = "showLegacyRollout = false"
COMPONENT_CHUNK = f"diff --git a/{COMPONENT_PATH} b/{COMPONENT_PATH}\n-old\n+{DIFF_QUOTE}\n"
SCRIPT_CHUNK = "diff --git a/bin/start b/bin/start\n-old\n+new\n"
GENERATED_CHUNK = "diff --git a/posthog/schema.py b/posthog/schema.py\n-old\n+new\n"
FLAGS_PATHS = [f"feature-flags/page-{number}" for number in range(200)]
FLAGS_PAGES = [f"https://posthog.com/docs/{path}" for path in FLAGS_PATHS]
INTERNAL_ONLY_DIFF = (
    "diff --git a/posthog/test/test_flags.py b/posthog/test/test_flags.py\n-old\n+new\n"
    "diff --git a/pnpm-lock.yaml b/pnpm-lock.yaml\n-old\n+new\n"
)
WRITER_LOGIN = "knowledge-writer[bot]"
DOCS_COMMIT_SHA = "e" * 40
DOCS_SOURCE = DocsSource(
    docs_repository="PostHog/posthog.com",
    sitemap_url="https://posthog.com/sitemap/sitemap-0.xml",
    docs_url_prefix="https://posthog.com/docs/",
)


def landed(commit_sha: str, pull_request_number: int = 7) -> LandedChange:
    return LandedChange(repository="PostHog/posthog", after=commit_sha, pull_request_number=pull_request_number)


class FakePostHogGitHub:
    def __init__(
        self,
        commit_sha: str,
        *,
        merged_commit_sha: str | None = None,
        comparison_with_default_branch: str = "behind",
        merge_diff: str = GENERATED_CHUNK + SCRIPT_CHUNK + COMPONENT_CHUNK,
        docs_page_paths: tuple[str, ...] = tuple(FLAGS_PATHS),
        pinned_docs_page_paths: tuple[str, ...] | None = None,
        docs_pull_requests: tuple[dict[str, object], ...] = (),
        docs_pull_request_comments: tuple[str, ...] = (),
        page_text_by_path: dict[str, str] | None = None,
        sheds_batch_reads: bool = False,
        merged_by: dict[str, str] | None = None,
        author_association: str = "MEMBER",
        body: str = "Removes the legacy rollout path.",
    ) -> None:
        self.body = body
        self.author_association = author_association
        self.commit_sha = commit_sha
        self.merged_commit_sha = merged_commit_sha or commit_sha
        self.comparison_with_default_branch = comparison_with_default_branch
        self.merge_diff = merge_diff
        self.docs_page_paths = docs_page_paths
        self.pinned_docs_page_paths = pinned_docs_page_paths or docs_page_paths
        self.docs_pull_requests = docs_pull_requests
        self.docs_pull_request_comments = docs_pull_request_comments
        self.page_text_by_path = page_text_by_path or {}
        self.sheds_batch_reads = sheds_batch_reads
        self.merged_by = merged_by or {"login": "octo-person", "type": "User"}

    def merged_pull_request(self) -> dict[str, object]:
        return {
            "number": 7,
            "title": "chore: drop legacy rollout",
            "body": self.body,
            "author_association": self.author_association,
            "html_url": "https://github.com/PostHog/posthog/pull/7",
            "merge_commit_sha": self.merged_commit_sha,
            "merged_at": "2026-10-27T00:00:00Z",
            "user": self.merged_by,
            "base": {"ref": "stack/parent-branch", "repo": {"default_branch": "master"}},
        }

    def api_request(
        self, method: str, path: str, *, priority: Priority | None = None, **_options: object
    ) -> requests.Response:
        if self.sheds_batch_reads and priority == Priority.BATCH:
            raise GitHubEgressBudgetExhausted("shed")
        if path.endswith("/pulls/7"):
            return github_response(json.dumps(self.merged_pull_request()))
        if path.endswith(f"/compare/master...{self.commit_sha}"):
            return github_response(json.dumps({"status": self.comparison_with_default_branch}))
        if path.endswith("/.gitattributes"):
            return github_response("# Generated code\nposthog/schema.py linguist-generated\n")
        if path.endswith(f"/commits/{self.commit_sha}"):
            return github_response(self.merge_diff)
        if path == "/repos/PostHog/posthog.com/commits":
            return github_response(json.dumps([{"sha": DOCS_COMMIT_SHA}]))
        if path in (
            "/repos/PostHog/posthog.com/git/trees/HEAD",
            f"/repos/PostHog/posthog.com/git/trees/{DOCS_COMMIT_SHA}",
        ):
            page_paths = self.docs_page_paths if path.endswith("/HEAD") else self.pinned_docs_page_paths
            tree = [{"path": f"contents/docs/{page_path}.mdx", "type": "blob"} for page_path in page_paths]
            return github_response(json.dumps({"tree": tree, "truncated": False}))
        if path == "/repos/PostHog/posthog.com/pulls":
            return github_response(json.dumps(list(self.docs_pull_requests)))
        if path == "/repos/PostHog/posthog.com/issues/41/comments":
            return github_response(json.dumps([{"body": comment} for comment in self.docs_pull_request_comments]))
        if path.startswith("/repos/PostHog/posthog.com/contents/contents/docs/"):
            page_path = path.removeprefix("/repos/PostHog/posthog.com/contents/contents/docs/").removesuffix(".mdx")
            if page_path not in self.page_text_by_path:
                return github_response("", status_code=404)
            return github_response(self.page_text_by_path[page_path])
        if path.endswith("/releases"):
            return github_response("", status_code=404)
        raise AssertionError(f"unexpected GitHub request {path}")


def docs_pull_request(
    author_login: str,
    body: str,
    *,
    author_association: str = "NONE",
    updated_at: str = "2026-10-28T00:00:00Z",
    created_at: str = "2026-10-26T00:00:00Z",
    source_reference: str = "Follows https://github.com/PostHog/posthog/pull/7",
) -> dict[str, object]:
    return {
        "number": 41,
        "state": "open",
        "html_url": "https://github.com/PostHog/posthog.com/pull/41",
        "updated_at": updated_at,
        "created_at": created_at,
        "user": {"login": author_login},
        "author_association": author_association,
        "head": {"ref": "knowledge-writer/0123456789ab", "repo": {"full_name": "PostHog/posthog.com"}},
        "title": "Document the flag banner",
        "body": f"{body}\n{source_reference}",
    }


def check_merge(
    commit_sha: str,
    github: FakePostHogGitHub,
    anthropic_client: Anthropic,
    *,
    is_final_attempt: bool = False,
    is_pinned_to_merge: bool = False,
    deadline: CheckDeadline | None = None,
) -> MergeCheckReport:
    return run_merge_check(
        landed(commit_sha),
        is_final_attempt=is_final_attempt,
        github=github,
        http=fake_sitemap(),
        anthropic_client=anthropic_client,
        source=DOCS_SOURCE,
        writer_login=WRITER_LOGIN,
        is_pinned_to_merge=is_pinned_to_merge,
        deadline=deadline,
    )


def github_response(body: str, status_code: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = body.encode()
    return response


def fake_sitemap() -> httpx.Client:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="".join(f"<loc>{url}</loc>" for url in FLAGS_PAGES))

    return httpx.Client(transport=httpx.MockTransport(respond))


def judge_with_parse(parse: Callable[..., object]) -> Anthropic:
    client = SimpleNamespace(messages=SimpleNamespace(parse=parse), default_headers={})
    client.with_options = lambda **_options: client
    return cast(Anthropic, client)


def merge_facts(
    release_state: ReleaseState = ReleaseState.GA,
    release_quote: str = "",
    *,
    rests_only_on_release_marker: bool = False,
    changed_page_paths: tuple[str, ...] = (),
    changed_page_quote: str = DIFF_QUOTE,
) -> MergeFacts:
    return MergeFacts(
        release_state=ReleaseStateFact(
            value=release_state, quote=release_quote, rests_only_on_release_marker=rests_only_on_release_marker
        ),
        audience=AudienceFact(value=Audience.CUSTOMER, quote=""),
        doc_impact=DocImpactFact(value=DocImpact.CHANGED_BEHAVIOR, quote="drop legacy rollout"),
        generated_only=YesNoFact(value=False, quote=""),
        no_public_page_fits=YesNoFact(value=False, quote=""),
        changed_pages=[
            ChangedPage(page_path=page_path, change_kind=DocsChangeKind.UPDATE, quote=changed_page_quote)
            for page_path in changed_page_paths
        ],
    )


def judge_recording(
    verdict: JudgeVerdict,
    judge_requests: list[dict],
    facts: MergeFacts | None = None,
    facts_requests: list[dict] | None = None,
) -> Anthropic:
    def parse(**request: object) -> object:
        if request["output_format"] is MergeFacts:
            if facts_requests is not None:
                facts_requests.append(request)
            return SimpleNamespace(stop_reason="end_turn", parsed_output=facts or merge_facts())
        judge_requests.append(request)
        return SimpleNamespace(stop_reason="end_turn", parsed_output=verdict)

    return judge_with_parse(parse)


def judge_returning_malformed_output() -> Anthropic:
    def parse(**_request: object) -> object:
        return JudgeVerdict.model_validate({"needs_docs": "maybe"})

    return judge_with_parse(parse)


@pytest.mark.parametrize(
    "merged_by, expected_author_login",
    [
        pytest.param({"login": "octo-person", "type": "User"}, "octo-person", id="human_author"),
        pytest.param({"login": "renovate[bot]", "type": "Bot"}, None, id="bot_author"),
    ],
)
def test_merge_judged_on_non_generated_diff_yields_every_read_page_once(
    merged_by: dict[str, str], expected_author_login: str | None
) -> None:
    commit_sha = "a" * 40
    judge_requests: list[dict] = []
    read_page_paths = (FLAGS_PATHS[-1], *FLAGS_PATHS[:2])
    github = FakePostHogGitHub(
        commit_sha,
        merged_by=merged_by,
        page_text_by_path={page_path: f"Text of {page_path}." for page_path in read_page_paths},
    )
    verdict = JudgeVerdict(
        needs_docs=True,
        change_kind=DocsChangeKind.UPDATE,
        page_urls=[FLAGS_PATHS[-1], *FLAGS_PATHS[:3], FLAGS_PATHS[-1], "feature-flags/not-listed"],
        reason="new option",
    )

    report = check_merge(
        commit_sha,
        github,
        judge_recording(verdict, judge_requests, merge_facts(changed_page_paths=read_page_paths)),
    )

    judge_content = judge_requests[0]["messages"][0]["content"]
    assert judge_requests[0]["system"] == JUDGE_INSTRUCTIONS
    assert FLAGS_PATHS[2] not in judge_content
    assert all(f"Text of {page_path}." in judge_content for page_path in read_page_paths)
    assert judge_content.endswith(f"<diff>\n{SCRIPT_CHUNK}{COMPONENT_CHUNK}\n</diff>")
    assert (report.needs_docs, report.change_kind) == (True, DocsChangeKind.UPDATE)
    assert report.page_urls == (FLAGS_PAGES[-1], *FLAGS_PAGES[:2])
    assert report.docs_content_root == "contents/docs/"
    assert (report.repository, report.pull_request_number) == ("PostHog/posthog", 7)
    assert report.author_login == expected_author_login
    assert [(row.criterion, row.value) for row in report.criteria] == [
        ("code_changed", "true"),
        ("knowledge_writer_docs_pr", "false"),
        ("author_release_status", "false"),
        ("other_docs_pr", "false"),
        ("not_editable_here", "0"),
        ("docs_version", "documented"),
        ("release_state", "ga"),
        ("audience", "customer"),
        ("doc_impact", "changed_behavior"),
        ("generated_only", "false"),
        ("no_public_page_fits", "false"),
        ("picked_pages", "3/3"),
        ("judge", "update"),
        ("outdated_sentence", "false"),
    ]


@pytest.mark.parametrize(
    "source_paths, expected_root",
    [
        pytest.param(("contents/docs/feature-flags/rollouts.mdx",), "contents/docs/", id="plain_folder"),
        pytest.param(
            ("app/(site)/docs/feature-flags/rollouts.mdx", "app/(site)/docs/(guides)/feature-flags/index.mdx"),
            "app/(site)/docs/",
            id="route_group_above_and_below_the_docs_folder",
        ),
    ],
)
def test_docs_content_root_is_the_real_folder_the_pages_sit_in(
    source_paths: tuple[str, ...], expected_root: str
) -> None:
    pages = [
        DocsPage(url=f"https://example.com/docs/{key}", key=key, source_path=source_path, version=None)
        for key, source_path in zip(["feature-flags/rollouts", "feature-flags"], source_paths)
    ]

    assert docs_content_root(pages) == expected_root


@pytest.mark.parametrize(
    "named_page_path",
    [
        pytest.param("product-analytics/alerts", id="unlisted"),
        pytest.param(FLAGS_PATHS[0], id="listed_but_unread"),
    ],
)
def test_update_naming_no_read_page_becomes_create(named_page_path: str) -> None:
    commit_sha = "c" * 40
    verdict = JudgeVerdict(
        needs_docs=True, change_kind=DocsChangeKind.UPDATE, page_urls=[named_page_path], reason="new option"
    )

    report = check_merge(commit_sha, FakePostHogGitHub(commit_sha), judge_recording(verdict, []))

    assert (report.needs_docs, report.change_kind, report.page_urls) == (True, DocsChangeKind.CREATE, ())


@pytest.mark.parametrize(
    "github_options, is_pinned_to_merge, not_editable_count",
    [
        pytest.param({"docs_page_paths": tuple(FLAGS_PATHS[:150])}, False, "50", id="head"),
        pytest.param(
            {
                "pinned_docs_page_paths": (*FLAGS_PATHS[:150], "feature-flags/retired-rollouts", "_snippets/flag-code"),
                "docs_pull_requests": (
                    docs_pull_request(WRITER_LOGIN, LINK_BACK_START, created_at="2026-10-28T00:00:00Z"),
                ),
            },
            True,
            "0",
            id="pinned_to_merge_ignores_later_pages_and_docs_pull_requests",
        ),
    ],
)
def test_sitemap_pages_without_a_docs_source_are_kept_from_the_picker(
    github_options: dict[str, Any], is_pinned_to_merge: bool, not_editable_count: str
) -> None:
    commit_sha = "d" * 40
    facts_requests: list[dict] = []
    verdict = JudgeVerdict(
        needs_docs=True, change_kind=DocsChangeKind.UPDATE, page_urls=[FLAGS_PATHS[-1]], reason="new option"
    )
    github = FakePostHogGitHub(commit_sha, **github_options)

    report = check_merge(
        commit_sha,
        github,
        judge_recording(verdict, [], facts_requests=facts_requests),
        is_pinned_to_merge=is_pinned_to_merge,
    )

    picker_page_list = facts_requests[0]["system"][1]["text"]
    assert FLAGS_PATHS[149] in picker_page_list and FLAGS_PATHS[-1] not in picker_page_list
    published_page_paths = [path for path in github.pinned_docs_page_paths if not path.startswith("_")]
    assert all(page_path in picker_page_list for page_path in published_page_paths)
    assert "_snippets" not in picker_page_list
    assert (report.change_kind, report.page_urls) == (DocsChangeKind.CREATE, ())
    assert ("not_editable_here", not_editable_count) in [(row.criterion, row.value) for row in report.criteria]


@pytest.mark.parametrize(
    "github_for, blocking_reason",
    [
        pytest.param(
            lambda commit_sha: FakePostHogGitHub(commit_sha, merge_diff=INTERNAL_ONLY_DIFF),
            "code_changed",
            id="tests_and_lockfile_only",
        ),
        pytest.param(
            lambda commit_sha: FakePostHogGitHub(
                commit_sha, docs_pull_requests=(docs_pull_request(WRITER_LOGIN, LINK_BACK_START),)
            ),
            "knowledge_writer_docs_pr",
            id="knowledge_writer_docs_pr_open",
        ),
        pytest.param(
            lambda commit_sha: FakePostHogGitHub(
                commit_sha,
                docs_pull_requests=(
                    docs_pull_request(
                        WRITER_LOGIN, LINK_BACK_START, updated_at="2026-09-01T00:00:00Z", source_reference=""
                    ),
                ),
                docs_pull_request_comments=("- https://github.com/PostHog/posthog/pull/7",),
            ),
            "knowledge_writer_docs_pr",
            id="stale_knowledge_writer_docs_pr_joined_by_comment",
        ),
        pytest.param(
            lambda commit_sha: FakePostHogGitHub(
                commit_sha, body="- Behind a flag <!-- release-status: behind-feature-flag -->"
            ),
            "author_release_status",
            id="author_marks_behind_feature_flag",
        ),
        pytest.param(
            lambda commit_sha: FakePostHogGitHub(
                commit_sha, body="- Behind a flag <!--release-status: behind-feature-flag-->"
            ),
            "author_release_status",
            id="author_marks_behind_feature_flag_without_spaces",
        ),
    ],
)
def test_a_blocking_gate_records_no_docs_without_a_judge_call(
    github_for: Callable[[str], FakePostHogGitHub], blocking_reason: str
) -> None:
    commit_sha = "9" * 40
    judge_requests: list[dict] = []
    verdict = JudgeVerdict(needs_docs=True, change_kind=DocsChangeKind.UPDATE, page_urls=[], reason="new option")

    report = check_merge(commit_sha, github_for(commit_sha), judge_recording(verdict, judge_requests))

    assert (report.needs_docs, report.reason, judge_requests) == (False, blocking_reason, [])


@pytest.mark.parametrize(
    "facts, expected_reason, is_judged, low_confidence",
    [
        pytest.param(
            merge_facts(ReleaseState.FLAGGED_OR_UNRELEASED, "drop legacy rollout"),
            "judge",
            True,
            False,
            id="quoted_flag_reaches_the_judge",
        ),
        pytest.param(
            merge_facts(ReleaseState.FLAGGED_OR_UNRELEASED, "behind the beta flag"),
            "judge",
            True,
            True,
            id="unquoted_flag_falls_back_to_ga",
        ),
        pytest.param(
            merge_facts(ReleaseState.FLAGGED_OR_UNRELEASED, "e"),
            "judge",
            True,
            True,
            id="token_quote_falls_back_to_ga",
        ),
        pytest.param(
            merge_facts(ReleaseState.FLAGGED_OR_UNRELEASED, "drop legacy rollout", rests_only_on_release_marker=True),
            "judge",
            True,
            True,
            id="release_marker_alone_only_lowers_confidence",
        ),
    ],
)
def test_a_release_fact_reaches_the_judge_and_only_quoted_evidence_keeps_confidence(
    facts: MergeFacts, expected_reason: str, is_judged: bool, low_confidence: bool
) -> None:
    commit_sha = "7" * 40
    judge_requests: list[dict] = []
    verdict = JudgeVerdict(needs_docs=True, change_kind=DocsChangeKind.CREATE, page_urls=[], reason="new option")

    report = check_merge(commit_sha, FakePostHogGitHub(commit_sha), judge_recording(verdict, judge_requests, facts))

    assert (report.reason, bool(judge_requests), report.low_confidence) == (expected_reason, is_judged, low_confidence)


def test_a_docs_pull_request_scan_past_its_page_cap_lowers_confidence() -> None:
    commit_sha = "4" * 40
    verdict = JudgeVerdict(needs_docs=True, change_kind=DocsChangeKind.CREATE, page_urls=[], reason="new option")
    unrelated_pull_requests = tuple(docs_pull_request("docs-person", "", source_reference="") for _ in range(100))
    github = FakePostHogGitHub(commit_sha, docs_pull_requests=unrelated_pull_requests)

    report = check_merge(commit_sha, github, judge_recording(verdict, []))

    assert (report.needs_docs, report.low_confidence) == (True, True)
    assert ("docs_pull_request_scan", "partial") in [(row.criterion, row.value) for row in report.criteria]


def test_a_shed_docs_pull_request_scan_retries_then_lowers_confidence_on_the_final_attempt() -> None:
    commit_sha = "3" * 40
    verdict = JudgeVerdict(needs_docs=True, change_kind=DocsChangeKind.CREATE, page_urls=[], reason="new option")
    github = FakePostHogGitHub(commit_sha, sheds_batch_reads=True)

    with pytest.raises(GitHubEgressBudgetExhausted):
        check_merge(commit_sha, github, judge_recording(verdict, []))
    report = check_merge(commit_sha, github, judge_recording(verdict, []), is_final_attempt=True)

    assert (report.needs_docs, report.low_confidence) == (True, True)


def test_a_failed_fact_call_retries_then_judges_with_low_confidence_on_the_final_attempt() -> None:
    commit_sha = "6" * 40
    judge_requests: list[dict] = []
    verdict = JudgeVerdict(needs_docs=True, change_kind=DocsChangeKind.CREATE, page_urls=[], reason="new option")

    def parse(**request: object) -> object:
        if request["output_format"] is MergeFacts:
            raise APITimeoutError(request=httpx.Request("POST", "https://gateway.example.com"))
        judge_requests.append(request)
        return SimpleNamespace(stop_reason="end_turn", parsed_output=verdict)

    with pytest.raises(APITimeoutError):
        check_merge(commit_sha, FakePostHogGitHub(commit_sha), judge_with_parse(parse))
    report = check_merge(commit_sha, FakePostHogGitHub(commit_sha), judge_with_parse(parse), is_final_attempt=True)

    assert (report.needs_docs, report.low_confidence, len(judge_requests)) == (True, True, 1)


@pytest.mark.parametrize(
    "author_association, change_kind",
    [
        pytest.param("MEMBER", DocsChangeKind.REVIEW_EXISTING, id="member"),
        pytest.param("NONE", DocsChangeKind.UPDATE, id="unmerged_outsider_ignored"),
    ],
)
def test_a_docs_pull_request_from_a_trusted_person_asks_to_review_it(
    author_association: str, change_kind: DocsChangeKind
) -> None:
    commit_sha = "8" * 40
    person_docs_pull_request = docs_pull_request("docs-person", "", author_association=author_association)
    verdict = JudgeVerdict(
        needs_docs=True, change_kind=DocsChangeKind.UPDATE, page_urls=[FLAGS_PATHS[0]], reason="new option"
    )
    github = FakePostHogGitHub(
        commit_sha,
        docs_pull_requests=(person_docs_pull_request,),
        page_text_by_path={FLAGS_PATHS[0]: "Rollouts page."},
    )

    report = check_merge(
        commit_sha, github, judge_recording(verdict, [], merge_facts(changed_page_paths=(FLAGS_PATHS[0],)))
    )

    assert (report.needs_docs, report.change_kind, report.page_urls) == (True, change_kind, (FLAGS_PAGES[0],))
    assert (str(person_docs_pull_request["html_url"]) in report.evidence) == (
        change_kind == DocsChangeKind.REVIEW_EXISTING
    )


FLAGS_PAGE_TEXT = "# Rollouts\n\nLegacy rollout lets you release a flag to a percentage of users.\n"
ONE_NAMED_PAGE = (FLAGS_PATHS[0],)
UNLISTED_TWO_LINE_PAGE_PATH = "pricing/legacy-rollout\nread: feature-flags/page-9"
OUTDATED_SENTENCE = "Legacy rollout lets you release a flag to a percentage of users."


@pytest.mark.parametrize(
    "judged_sentences, named_page_paths, expected, expected_picked_pages",
    [
        pytest.param(
            [OUTDATED_SENTENCE],
            ONE_NAMED_PAGE,
            (True, (FLAGS_PAGES[0],), False),
            ("1/1", f"read: {FLAGS_PATHS[0]}"),
            id="judge_quotes_page_sentence",
        ),
        pytest.param(
            ["Rollouts are great."],
            ONE_NAMED_PAGE,
            (True, (FLAGS_PAGES[0],), True),
            ("1/1", f"read: {FLAGS_PATHS[0]}"),
            id="judge_unquoted_sentence",
        ),
        pytest.param(
            [OUTDATED_SENTENCE],
            (FLAGS_PATHS[0], UNLISTED_TWO_LINE_PAGE_PATH, FLAGS_PATHS[1], FLAGS_PATHS[0]),
            (True, (FLAGS_PAGES[0],), False),
            (
                "1/3",
                f"read: {FLAGS_PATHS[0]}\n"
                "not_listed: pricing/legacy-rollout read: feature-flags/page-9\n"
                f"read_failed: {FLAGS_PATHS[1]}",
            ),
            id="picker_names_unlisted_and_unreadable_pages",
        ),
    ],
)
def test_the_decision_reads_named_pages_and_trusts_only_quoted_sentences(
    judged_sentences: list[str],
    named_page_paths: tuple[str, ...],
    expected: tuple[bool, tuple[str, ...], bool],
    expected_picked_pages: tuple[str, str],
) -> None:
    commit_sha = "9" * 40
    judge_requests: list[dict] = []
    verdict = JudgeVerdict(
        needs_docs=True,
        change_kind=DocsChangeKind.UPDATE,
        page_urls=[FLAGS_PATHS[0]],
        outdated_sentences=judged_sentences,
        reason="rollout removed",
    )
    github = FakePostHogGitHub(commit_sha, page_text_by_path={FLAGS_PATHS[0]: FLAGS_PAGE_TEXT})
    facts = merge_facts(changed_page_paths=named_page_paths)

    report = check_merge(commit_sha, github, judge_recording(verdict, judge_requests, facts))

    assert (report.needs_docs, report.page_urls, report.low_confidence) == expected
    assert all(OUTDATED_SENTENCE in request["messages"][0]["content"] for request in judge_requests)
    assert (f'- {FLAGS_PAGES[0]} (update): "{DIFF_QUOTE}"' in report.evidence) == (FLAGS_PAGES[0] in report.page_urls)
    assert (f'- outdated: "{OUTDATED_SENTENCE}"' in report.evidence) == (OUTDATED_SENTENCE in judged_sentences)
    picked_pages = next(row for row in report.criteria if row.criterion == "picked_pages")
    assert (picked_pages.value, picked_pages.evidence) == expected_picked_pages


def test_a_check_past_its_deadline_stops_before_a_model_call() -> None:
    commit_sha = "5" * 40
    model_requests: list[dict] = []

    def parse(**request: object) -> object:
        model_requests.append(request)
        return SimpleNamespace(stop_reason="end_turn", parsed_output=merge_facts())

    with pytest.raises(CheckDeadlineExceeded):
        check_merge(
            commit_sha, FakePostHogGitHub(commit_sha), judge_with_parse(parse), deadline=CheckDeadline(expires_at=0)
        )

    assert model_requests == []


@pytest.mark.parametrize(
    "changed_page_quote, merge_diff, is_page_named_in_evidence",
    [
        pytest.param(DIFF_QUOTE, COMPONENT_CHUNK, True, id="quote_from_the_diff"),
        pytest.param("chore: drop legacy rollout", COMPONENT_CHUNK, False, id="quote_from_the_pull_request_title"),
        pytest.param(
            f"const rolloutLabel = 'Legacy' {DIFF_QUOTE}",
            f"diff --git a/{COMPONENT_PATH} b/{COMPONENT_PATH}\n const rolloutLabel = 'Legacy'\n-old\n+{DIFF_QUOTE}\n",
            True,
            id="quote_spanning_new_side_lines_split_by_a_removed_line",
        ),
    ],
)
def test_only_a_diff_quote_names_a_changed_page(
    changed_page_quote: str, merge_diff: str, is_page_named_in_evidence: bool
) -> None:
    commit_sha = "8" * 40
    github = FakePostHogGitHub(commit_sha, merge_diff=merge_diff, page_text_by_path={FLAGS_PATHS[0]: FLAGS_PAGE_TEXT})
    facts = merge_facts(changed_page_paths=ONE_NAMED_PAGE, changed_page_quote=changed_page_quote)
    verdict = JudgeVerdict(
        needs_docs=True, change_kind=DocsChangeKind.UPDATE, page_urls=[FLAGS_PATHS[0]], reason="rollout removed"
    )

    judge_requests: list[dict] = []

    report = check_merge(commit_sha, github, judge_recording(verdict, judge_requests, facts))

    assert (f"- {FLAGS_PAGES[0]} (update):" in report.evidence) == is_page_named_in_evidence
    assert [OUTDATED_SENTENCE in request["messages"][0]["content"] for request in judge_requests] == [True]


@pytest.mark.parametrize("author_association, is_author_text_read", [("MEMBER", True), ("CONTRIBUTOR", False)])
def test_only_a_trusted_author_title_and_description_reach_the_models(
    author_association: str, is_author_text_read: bool
) -> None:
    commit_sha = "a" * 40
    github = FakePostHogGitHub(commit_sha, author_association=author_association)
    model_requests: list[dict] = []
    verdict = JudgeVerdict(needs_docs=False, change_kind=None, page_urls=[], reason="internal only")

    def parse(**request: object) -> object:
        model_requests.append(request)
        output = merge_facts() if request["output_format"] is MergeFacts else verdict
        return SimpleNamespace(stop_reason="end_turn", parsed_output=output)

    check_merge(commit_sha, github, judge_with_parse(parse))

    sent_text = json.dumps([request["messages"] for request in model_requests], default=str)
    assert ("chore: drop legacy rollout" in sent_text) == is_author_text_read
    assert ("Removes the legacy rollout path." in sent_text) == is_author_text_read


def test_malformed_judge_output_declines_instead_of_raising() -> None:
    commit_sha = "b" * 40

    report = check_merge(commit_sha, FakePostHogGitHub(commit_sha), judge_returning_malformed_output())

    assert (report.needs_docs, report.reason) == (False, "judge_declined")


def test_a_pull_request_naming_another_merge_commit_is_retried_then_recorded_without_a_judge_call() -> None:
    commit_sha = "e" * 40
    github = FakePostHogGitHub(commit_sha, merged_commit_sha="d" * 40)

    with pytest.raises(MergeNotConfirmed):
        check_merge(commit_sha, github, judge_returning_malformed_output())
    report = check_merge(commit_sha, github, judge_returning_malformed_output(), is_final_attempt=True)

    assert (report.needs_docs, report.reason) == (False, "no_pull_request")


@pytest.mark.parametrize("comparison_with_default_branch", ["ahead", "diverged"])
def test_a_merge_into_a_branch_that_never_reached_the_default_branch_is_retried_then_recorded(
    comparison_with_default_branch: str,
) -> None:
    commit_sha = "f" * 40
    github = FakePostHogGitHub(commit_sha, comparison_with_default_branch=comparison_with_default_branch)

    with pytest.raises(MergeNotOnDefaultBranch):
        check_merge(commit_sha, github, judge_returning_malformed_output())
    report = check_merge(commit_sha, github, judge_returning_malformed_output(), is_final_attempt=True)

    assert (report.needs_docs, report.reason) == (False, "not_on_default_branch")


def test_a_diff_path_cannot_read_outside_the_repository_contents() -> None:
    requested_paths: list[str] = []

    class RecordingGitHub:
        def api_request(self, method: str, path: str, **_request: object) -> requests.Response:
            requested_paths.append(path)
            response = requests.Response()
            response.status_code = 200
            response._content = b"text"
            return response

    traversal_paths = ["%2e%2e/%2e%2e/orgs/PostHog", "docs/../../orgs/PostHog", "posthog/models/team.py"]
    read_page_sources(
        RecordingGitHub(), "PostHog/posthog", {path: path for path in traversal_paths}, docs_commit_sha=None
    )
    assert requested_paths == [
        "/repos/PostHog/posthog/contents/%252e%252e/%252e%252e/orgs/PostHog",
        "/repos/PostHog/posthog/contents/posthog/models/team.py",
    ]


def test_judge_call_labels_its_stage_and_keeps_the_client_labels(settings: Any) -> None:
    settings.AI_GATEWAY_URL = "https://ai-gateway.example.com/v1"
    settings.AI_GATEWAY_API_KEY = "phs_test"
    commit_sha = "c" * 40
    sent_labels: list[dict[str, str]] = []
    verdict_text = json.dumps({"needs_docs": False, "change_kind": None, "page_urls": [], "reason": "internal"})

    def respond(request: httpx.Request) -> httpx.Response:
        sent_labels.append(json.loads(request.headers[GATEWAY_LABELS_HEADER]))
        return httpx.Response(
            200,
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-5-5",
                "content": [{"type": "text", "text": verdict_text}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    with judge_client(commit_sha) as client:
        verdict = judge_merge(
            client.with_options(http_client=httpx.Client(transport=httpx.MockTransport(respond))),
            title="Rename an internal helper",
            judged_diff=COMPONENT_CHUNK,
            page_text_by_key={},
        )

    assert verdict.reason == "internal"
    assert sent_labels == [{"commit_sha": commit_sha, "ai_product": "knowledge_writer", "ai_stage": "judge"}]
