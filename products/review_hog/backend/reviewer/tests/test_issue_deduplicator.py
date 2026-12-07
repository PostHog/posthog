from typing import Any, Literal

import pytest
from unittest.mock import AsyncMock, patch

from temporalio.exceptions import ApplicationError

from products.review_hog.backend.reviewer.artefact_content import ReviewIssueFinding, ValidationVerdict
from products.review_hog.backend.reviewer.constants import (
    DEDUP_MODEL,
    DEDUP_ONESHOT_MAX_FINDINGS,
    DEDUP_REASONING_EFFORT,
    DEDUP_RUNTIME_ADAPTER,
    FLASH_DEDUP_MODEL,
    FLASH_DEDUP_REASONING_EFFORT,
    REVIEW_HOG_FINDING_MARKER,
)
from products.review_hog.backend.reviewer.models.github_meta import PRComment, PRMetadata
from products.review_hog.backend.reviewer.models.issue_deduplicator import DuplicateIssue, IssueDeduplication
from products.review_hog.backend.reviewer.models.issues_review import Issue, IssuePriority, LineRange
from products.review_hog.backend.reviewer.tests.conftest import create_mock_run_sandbox_review
from products.review_hog.backend.reviewer.tools.issue_deduplicator import (
    AlreadyRaised,
    DedupOutcome,
    Duplicate,
    _comment_range,
    _select_dedup_candidates,
    already_raised,
    deduplicate_issues,
)

_MODULE = "products.review_hog.backend.reviewer.tools.issue_deduplicator"


def _issue(issue_id: str, file: str, start: int, end: int | None) -> Issue:
    return Issue(
        id=issue_id,
        title=f"Issue {issue_id}",
        file=file,
        lines=[LineRange(start=start, end=end)],
        issue="problem",
        suggestion="fix",
        priority=IssuePriority.SHOULD_FIX,
    )


def _prior_finding(
    file: str, start: int, end: int, *, dismissed: bool
) -> tuple[ReviewIssueFinding, ValidationVerdict | None]:
    finding = ReviewIssueFinding(
        issue_key=f"1-{file}-{start}",
        run_index=1,
        title="prior finding",
        file=file,
        lines=[LineRange(start=start, end=end)],
        body="previously found problem",
        suggestion="fix",
        priority=IssuePriority.SHOULD_FIX,
    )
    verdict = (
        ValidationVerdict(issue_key=finding.issue_key, is_valid=False, argumentation="not real") if dismissed else None
    )
    return finding, verdict


def _prior_comment(path: str, line: int, user: str) -> PRComment:
    # A prior inline comment. The dedup never branches on the author — it's passed to the LLM as
    # context only.
    return PRComment(
        id=77,
        path=path,
        line=line,
        body="x",
        diff_hunk="",
        user=user,
        created_at="2024-01-01",
    )


# --- Pure pre-filter functions (Pattern A) -----------------------------------


def test_select_dedup_candidates_partitions_by_position() -> None:
    issues = [
        _issue("1-1", "src/auth.py", 45, 50),  # collides with 2-1
        _issue("2-1", "src/auth.py", 48, 55),  # overlaps 1-1
        _issue("1-2", "src/config.py", 23, 25),  # isolated
    ]

    candidates, unique = _select_dedup_candidates(issues, prior_ranges=[])

    assert {c.id for c in candidates} == {"1-1", "2-1"}
    assert {u.id for u in unique} == {"1-2"}


def test_select_dedup_candidates_collision_with_prior_comment() -> None:
    # A lone issue becomes a candidate when a prior bot comment sits inside its line range.
    issues = [_issue("1-1", "src/auth.py", 45, 50)]

    candidates, unique = _select_dedup_candidates(issues, prior_ranges=[("src/auth.py", LineRange(start=47, end=47))])

    assert {c.id for c in candidates} == {"1-1"}
    assert unique == []


def test_select_dedup_candidates_prior_comment_in_other_file_does_not_collide() -> None:
    # A prior comment on a different file, outside the range, or on the other diff side must not pull the issue in.
    issues = [_issue("1-1", "src/auth.py", 45, 50)]

    candidates, unique = _select_dedup_candidates(
        issues,
        prior_ranges=[
            ("src/other.py", LineRange(start=47, end=47)),
            ("src/auth.py", LineRange(start=99, end=99)),
            ("src/auth.py", LineRange(start=47, end=47, side="LEFT")),
        ],
    )

    assert candidates == []
    assert {u.id for u in unique} == {"1-1"}


def _ranged_comment(line: int | None, start_line: int | None, side: Literal["LEFT", "RIGHT"] = "RIGHT") -> PRComment:
    return PRComment(
        path="src/auth.py",
        line=line,
        start_line=start_line,
        side=side,
        body="x",
        diff_hunk="",
        user="greptile-apps[bot]",
        created_at="2024-01-01",
    )


def test_comment_range_resolves_span_or_none() -> None:
    assert _comment_range(_ranged_comment(line=47, start_line=None)) == ("src/auth.py", LineRange(start=47, end=47))
    # A multi-line comment spans [start_line, line] — not just its end line.
    assert _comment_range(_ranged_comment(line=20, start_line=10)) == ("src/auth.py", LineRange(start=10, end=20))
    # Falls back to start_line when line is absent.
    assert _comment_range(_ranged_comment(line=None, start_line=42)) == ("src/auth.py", LineRange(start=42, end=42))
    assert _comment_range(_ranged_comment(line=None, start_line=None)) is None
    assert _comment_range(_ranged_comment(line=47, start_line=None, side="LEFT")) == (
        "src/auth.py",
        LineRange(start=47, end=47, side="LEFT"),
    )


@pytest.mark.parametrize("commented_file,is_candidate", [("src/auth.py", True), ("src/other.py", False)])
def test_a_comment_anywhere_in_the_file_makes_an_issue_a_candidate(commented_file: str, is_candidate: bool) -> None:
    # Full's review no longer sees other reviewers' comments, so it often raises their problem on other
    # lines of the same file; a line-only match would post it again as a duplicate thread.
    issues = [_issue("1-1", "src/auth.py", 45, 50)]

    candidates, _ = _select_dedup_candidates(issues, prior_ranges=[], commented_files={commented_file})

    assert bool(candidates) is is_candidate


def test_multiline_comment_collides_across_its_whole_range() -> None:
    # Collapsing a multi-line comment (10-20) to its end line let a finding on 12-14 skip the LLM
    # dedup entirely and re-post what a reviewer already raised; only end-line hits collided.
    rng = _comment_range(_ranged_comment(line=20, start_line=10))
    assert rng is not None
    inside = _issue("1-1", "src/auth.py", 12, 14)
    outside = _issue("1-2", "src/auth.py", 30, 31)

    candidates, unique = _select_dedup_candidates([inside, outside], prior_ranges=[rng])

    assert {c.id for c in candidates} == {"1-1"}
    assert {u.id for u in unique} == {"1-2"}


# --- deduplicate_issues orchestration (Pattern B: only the LLM executor seams are mocked) ---
# Within the one-shot gate (every small set below) the LLM dedupe is `run_oneshot_review`; the
# sandbox seam only fires above DEDUP_ONESHOT_MAX_FINDINGS (covered by the routing test).


@pytest.mark.asyncio
async def test_deduplicate_empty_issues_returns_empty_without_llm(pr_metadata: PRMetadata) -> None:
    with (
        patch(f"{_MODULE}.run_oneshot_review") as mock_oneshot,
        patch(f"{_MODULE}.run_sandbox_review") as mock_sandbox,
    ):
        result = await deduplicate_issues(
            team_id=1,
            user_id=1,
            issues=[],
            pr_metadata=pr_metadata,
            pr_comments=[],
            prior_findings=[],
            branch="test-branch",
            repository="test/repo",
        )

    assert result.kept == []
    mock_oneshot.assert_not_called()
    mock_sandbox.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("for_flash", [False, True])
async def test_deduplicate_no_positional_collision_reaches_only_the_flash_llm_call(
    pr_metadata: PRMetadata, for_flash: bool
) -> None:
    # Distinct files/lines and no prior comments: the pipeline skips its LLM dedupe, while a Flash
    # dedup still sends every finding, because a restated root cause often sits on other lines.
    issues = [
        _issue("1-1", "src/a.py", 10, 20),
        _issue("1-2", "src/b.py", 30, 40),
        _issue("1-3", "src/c.py", 50, 60),
    ]
    flash_drops_one = IssueDeduplication(duplicates=[DuplicateIssue(id="1-2", duplicate_of="1-1")])

    with (
        patch(f"{_MODULE}.run_oneshot_review") as mock_oneshot,
        patch(f"{_MODULE}.run_sandbox_review") as mock_sandbox,
        patch(f"{_MODULE}.run_oneshot_openai_review", new=AsyncMock(return_value=flash_drops_one)) as mock_openai,
    ):
        result = await deduplicate_issues(
            team_id=1,
            user_id=1,
            issues=issues,
            pr_metadata=pr_metadata,
            pr_comments=[],
            prior_findings=[],
            branch="test-branch",
            repository="test/repo",
            for_flash=for_flash,
        )

    mock_oneshot.assert_not_called()
    mock_sandbox.assert_not_called()
    assert mock_openai.called == for_flash
    assert [i.id for i in result.kept] == (["1-1", "1-3"] if for_flash else ["1-1", "1-2", "1-3"])


@pytest.mark.asyncio
async def test_deduplicate_drops_llm_flagged_duplicate_keeps_isolated(pr_metadata: PRMetadata) -> None:
    # 1-1 and 2-1 collide (same file + lines); 1-2 is isolated and must survive untouched.
    issues = [
        _issue("1-1", "src/auth.py", 45, 50),
        _issue("2-1", "src/auth.py", 45, 50),
        _issue("1-2", "src/other.py", 10, 12),
    ]
    dedup = IssueDeduplication(duplicates=[DuplicateIssue(id="2-1", duplicate_of="1-1")])

    with patch(f"{_MODULE}.run_oneshot_review", create_mock_run_sandbox_review(dedup)):
        result = await deduplicate_issues(
            team_id=1,
            user_id=1,
            issues=issues,
            pr_metadata=pr_metadata,
            pr_comments=[],
            prior_findings=[],
            branch="test-branch",
            repository="test/repo",
        )

    # The flagged duplicate is dropped; the kept candidate and the isolated issue survive.
    assert {i.id for i in result.kept} == {"1-1", "1-2"}


@pytest.mark.asyncio
async def test_deduplicate_prior_comment_makes_issue_a_candidate(pr_metadata: PRMetadata) -> None:
    # Any prior inline comment overlapping a finding sends it to the LLM, which drops it. The author
    # is a non-privileged handle on purpose: dedup no longer filters by author (it used to recognize
    # one hardcoded bot), and nothing in our code branches on who wrote the comment.
    issues = [_issue("1-1", "src/auth.py", 45, 50)]
    comments = [_prior_comment("src/auth.py", 47, user="some-reviewer[bot]")]
    dedup = IssueDeduplication(duplicates=[DuplicateIssue(id="1-1", duplicate_of=str(comments[0].id))])

    with patch(f"{_MODULE}.run_oneshot_review", create_mock_run_sandbox_review(dedup)):
        result = await deduplicate_issues(
            team_id=1,
            user_id=1,
            issues=issues,
            pr_metadata=pr_metadata,
            pr_comments=comments,
            prior_findings=[],
            branch="test-branch",
            repository="test/repo",
        )

    assert result.kept == []
    # Full lists what a PR comment already raises, so the removal must keep which comment it repeats.
    assert [duplicate.duplicate_of for duplicate in result.duplicates] == [str(comments[0].id)]


@pytest.mark.asyncio
async def test_deduplicate_prior_turn_finding_makes_issue_a_candidate(pr_metadata: PRMetadata) -> None:
    # A re-found problem an earlier turn already ruled on must reach the LLM dedup (which drops it)
    # even with no other issue or comment nearby — otherwise it re-enters validation every turn.
    issues = [_issue("1-1", "src/auth.py", 45, 50)]
    prior = [_prior_finding("src/auth.py", 46, 48, dismissed=True)]
    dedup = IssueDeduplication(duplicates=[DuplicateIssue(id="1-1", duplicate_of=prior[0][0].issue_key)])

    with patch(f"{_MODULE}.run_oneshot_review", create_mock_run_sandbox_review(dedup)):
        result = await deduplicate_issues(
            team_id=1,
            user_id=1,
            issues=issues,
            pr_metadata=pr_metadata,
            pr_comments=[],
            prior_findings=prior,
            branch="test-branch",
            repository="test/repo",
        )

    assert result.kept == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "issue_count,for_flash,expected_route",
    [
        (DEDUP_ONESHOT_MAX_FINDINGS, False, "oneshot"),
        (DEDUP_ONESHOT_MAX_FINDINGS + 1, False, "sandbox"),
        (DEDUP_ONESHOT_MAX_FINDINGS + 1, True, "openai"),
    ],
)
async def test_dedup_llm_call_routes_by_oneshot_gate(
    pr_metadata: PRMetadata, issue_count: int, for_flash: bool, expected_route: str
) -> None:
    # The gate counts issues entering dedup and is inclusive: within it the dedupe is a direct
    # one-shot gateway call; above it the previous sandbox path is kept. Every issue shares the same
    # file+lines so the positional pre-filter always produces candidates and the LLM call fires.
    # A Flash dedup skips the gate: it always runs on its own OpenAI pins, never on Anthropic ones.
    issues = [_issue(f"1-{i}", "src/auth.py", 45, 50) for i in range(issue_count)]
    keep_all = IssueDeduplication(duplicates=[])

    with (
        patch(f"{_MODULE}.run_oneshot_review", new=AsyncMock(return_value=keep_all)) as mock_oneshot,
        patch(f"{_MODULE}.run_sandbox_review", new=AsyncMock(return_value=keep_all)) as mock_sandbox,
        patch(f"{_MODULE}.run_oneshot_openai_review", new=AsyncMock(return_value=keep_all)) as mock_openai,
    ):
        result = await deduplicate_issues(
            team_id=1,
            user_id=1,
            issues=issues,
            pr_metadata=pr_metadata,
            pr_comments=[],
            prior_findings=[],
            branch="test-branch",
            repository="test/repo",
            for_flash=for_flash,
        )

    assert len(result.kept) == issue_count
    routes = {"oneshot": mock_oneshot, "sandbox": mock_sandbox, "openai": mock_openai}
    assert [name for name, mock in routes.items() if mock.called] == [expected_route]
    # Every route asks what each duplicate repeats, because Full lists the comments its findings repeat.
    instructions = routes[expected_route].call_args.kwargs["prompt"].split("JSON Schema:")[0]
    assert "`duplicate_of`" in instructions
    if expected_route == "sandbox":
        # The pin kwargs default to None, so dropping them at this call site would silently fall
        # back to the sandbox default model — same contract as the chunking and review pin tests.
        kwargs = mock_sandbox.call_args.kwargs
        assert (kwargs["runtime_adapter"], kwargs["model"], kwargs["reasoning_effort"]) == (
            DEDUP_RUNTIME_ADAPTER,
            DEDUP_MODEL,
            DEDUP_REASONING_EFFORT,
        )
    if expected_route == "openai":
        kwargs = mock_openai.call_args.kwargs
        assert (kwargs["model"], kwargs["reasoning_effort"]) == (FLASH_DEDUP_MODEL, FLASH_DEDUP_REASONING_EFFORT)


@pytest.mark.asyncio
async def test_deduplicate_propagates_llm_failure(pr_metadata: PRMetadata) -> None:
    # The executor raises on failure (instead of returning None); deduplicate_issues lets it
    # propagate so the dedup activity fails, is retried, then fails the run loudly.
    issues = [
        _issue("1-1", "src/auth.py", 45, 50),
        _issue("2-1", "src/auth.py", 45, 50),
    ]

    async def mock_failure(**kwargs: Any) -> None:
        raise RuntimeError("llm call crashed")

    with (
        patch(f"{_MODULE}.run_oneshot_review", mock_failure),
        pytest.raises(RuntimeError, match="llm call crashed"),
    ):
        await deduplicate_issues(
            team_id=1,
            user_id=1,
            issues=issues,
            pr_metadata=pr_metadata,
            pr_comments=[],
            prior_findings=[],
            branch="test-branch",
            repository="test/repo",
        )


_REPEAT = _issue("2000-1-1", "src/auth.py", 45, 50)
_SAME_LINES = [_issue("2000-1-2", "src/db.py", 5, 6), _issue("2000-1-3", "src/db.py", 5, 6)]
_PRIOR = _prior_finding("src/auth.py", 46, 48, dismissed=False)


async def _dedupe_with_a_failing_flash_call(
    pr_metadata: PRMetadata, *, non_retryable: bool, final_attempt: bool
) -> DedupOutcome:
    failing_call = AsyncMock(side_effect=ApplicationError("gateway rejected the model", non_retryable=non_retryable))
    with patch(f"{_MODULE}.run_oneshot_openai_review", failing_call):
        return await deduplicate_issues(
            team_id=1,
            user_id=1,
            issues=[_REPEAT, *_SAME_LINES],
            pr_metadata=pr_metadata,
            pr_comments=[],
            prior_findings=[_PRIOR],
            branch="test-branch",
            repository="test/repo",
            for_flash=True,
            fall_back_on_any_error=final_attempt,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "non_retryable,final_attempt",
    [
        pytest.param(True, False, id="client_error_falls_back_at_once"),
        pytest.param(False, True, id="transient_error_on_the_last_attempt"),
    ],
)
async def test_flash_dedup_failure_falls_back_to_the_positional_pre_filter(
    pr_metadata: PRMetadata, non_retryable: bool, final_attempt: bool
) -> None:
    # The review sessions already ran and paid for their findings, so a gateway that rejects the
    # dedup model must not fail the turn. Without the LLM, only a repeat of earlier coverage drops;
    # two findings of this turn on the same lines may raise different problems, so both stay.
    outcome = await _dedupe_with_a_failing_flash_call(
        pr_metadata, non_retryable=non_retryable, final_attempt=final_attempt
    )

    assert outcome.fell_back
    assert [issue.id for issue in outcome.kept] == ["2000-1-2", "2000-1-3"]
    assert [(duplicate.issue.id, duplicate.duplicate_of) for duplicate in outcome.duplicates] == [
        ("2000-1-1", _PRIOR[0].issue_key)
    ]


@pytest.mark.asyncio
async def test_flash_dedup_transient_failure_retries_before_the_last_attempt(pr_metadata: PRMetadata) -> None:
    # A transient gateway error usually clears on the activity's next attempt, which keeps the LLM
    # dedup; falling back at once would trade it for the coarser positional one.
    with pytest.raises(ApplicationError):
        await _dedupe_with_a_failing_flash_call(pr_metadata, non_retryable=False, final_attempt=False)


def test_already_raised_lists_each_other_reviewers_comment_once() -> None:
    # The status comment says another reviewer already raised these. ReviewHog's own comments and earlier
    # findings must not appear, a human who pastes ReviewHog's public marker must not leave the list, and
    # several perspectives repeating one comment must not fill the list with copies of it.
    def comment(comment_id: int, user: str, body: str = "Retries can double charge") -> PRComment:
        return PRComment(id=comment_id, path="a.py", line=5, body=body, diff_hunk="", user=user, created_at="c")

    own_body = f"**P2 · Old**\n\nx\n\n{REVIEW_HOG_FINDING_MARKER}"
    comments = [
        comment(1, "greptile-apps[bot]"),
        comment(2, "posthog[bot]", own_body),
        comment(3, "someone", own_body),
    ]
    must_fix = _issue("1-4", "a.py", 5, 6).model_copy(update={"priority": IssuePriority.MUST_FIX})
    duplicates = [
        Duplicate(issue=_issue("1-1", "a.py", 5, 6), duplicate_of="1"),
        Duplicate(issue=must_fix, duplicate_of="1"),
        Duplicate(issue=_issue("1-2", "a.py", 9, 9), duplicate_of="2"),
        Duplicate(issue=_issue("1-3", "a.py", 20, 21), duplicate_of="r1:a.py:20"),
        Duplicate(issue=_issue("1-5", "a.py", 5, 5), duplicate_of="3"),
    ]

    raised = already_raised(duplicates, comments, None)

    assert raised == [
        AlreadyRaised(title="Issue 1-4", level="P1", comment_id=1, commenter="greptile-apps[bot]"),
        AlreadyRaised(title="Issue 1-5", level="P2", comment_id=3, commenter="someone"),
    ]
