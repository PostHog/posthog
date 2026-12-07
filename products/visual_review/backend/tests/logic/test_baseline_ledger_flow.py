from datetime import timedelta

import pytest

from products.visual_review.backend.db import WRITER_DB
from products.visual_review.backend.facade import api
from products.visual_review.backend.facade.enums import (
    BaselineApprovalState,
    BaselineMode,
    DecisionAction,
    DecisionChannel,
    ReviewState,
    RunPurpose,
    RunStatus,
    RunType,
)
from products.visual_review.backend.logic import (
    approvals,
    baseline_approvals,
    baseline_resolution,
    ci_status,
    errors,
    gating,
    github_api,
    ledger,
    ledger_advance,
    reopen as reopen_logic,
    runs,
    toleration,
)
from products.visual_review.backend.logic.baseline_record import record_for_run
from products.visual_review.backend.models import (
    BaselineApproval,
    BaselineCommit,
    QuarantinedIdentifier,
    Repo,
    Run,
    ToleratedHash,
)
from products.visual_review.backend.tests.conftest import PRODUCT_DATABASES
from products.visual_review.backend.tests.logic.ledger_fakes import (
    DEFAULT_BRANCH,
    SEED,
    FakeGit,
    LedgerFlow,
    approve,
    seeded_repo,
    set_baseline_mode,
)

RED = (255, 0, 0, 255)
BLUE = (0, 0, 255, 255)
GREEN = (0, 255, 0, 255)
GREY = (128, 128, 128, 255)
YELLOW = (255, 255, 0, 255)
CYAN = (0, 255, 255, 255)
MAGENTA = (255, 0, 255, 255)


@pytest.fixture
def repo(team) -> Repo:
    return seeded_repo(team.id, BaselineMode.LEDGER)


@pytest.fixture
def git(mocker) -> FakeGit:
    return FakeGit(mocker, SEED)


@pytest.fixture
def flow(repo, mocker) -> LedgerFlow:
    flow = LedgerFlow(repo, mocker)
    flow.picture("b0", RED)
    flow.picture("b1", BLUE)
    flow.picture("b2", GREEN)
    flow.picture("c0", GREY)
    flow.picture("g1", YELLOW)
    flow.picture("b9", CYAN)
    flow.picture("t1", MAGENTA)
    return flow


@pytest.fixture
def finalize(user, django_capture_on_commit_callbacks):
    def finalize(run: Run) -> None:
        with django_capture_on_commit_callbacks(using=WRITER_DB, execute=True):
            approvals.finalize_run(run_id=run.id, user_id=user.id, approve_all=True)

    return finalize


def _ledger(repo: Repo) -> dict[str, str]:
    head = ledger.cursor(repo.id)
    assert head is not None
    return ledger.ledger_at(repo.id, RunType.STORYBOOK, head.position)


def _approvals(repo: Repo) -> list[tuple[int, str, str, str, str, str]]:
    return list(
        BaselineApproval.objects.filter(repo=repo)
        .order_by("pr_number", "approved_at")
        .values_list("pr_number", "content_hash", "ledger_base_hash", "effective_base_hash", "state", "evidence")
    )


def _drift(run: Run) -> tuple[int, int, int]:
    return run.changed_count, run.new_count, run.removed_count


def _last_status(flow: LedgerFlow, commit_sha: str) -> tuple[str, str]:
    posts = [call.kwargs for call in flow.statuses.call_args_list if call.args[1] == commit_sha]
    return posts[-1]["state"], posts[-1]["description"]


def _queue_run(flow: LedgerFlow, git: FakeGit, sha: str, pr_head: str, renders: dict[str, str]) -> Run:
    git.commit(sha, git.head, pr_head)
    return flow.run(sha, renders, branch=f"trunk-merge/{sha}", purpose=RunPurpose.OBSERVE)


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
class TestLedgerFlow:
    def test_approval_carries_over_a_push_lands_after_the_queue_reproduces_it(self, repo, git, flow, finalize) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        first = flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="feat-1", pr_number=1)
        assert gating.count_gating(first) == 1

        finalize(first)

        assert _approvals(repo) == [(1, "b1", "b0", "b0", BaselineApprovalState.OPEN, "")]
        flow.commit_to_github.assert_not_called()
        flow.rerun.assert_not_called()

        # The default branch still renders the old picture, and a default-branch run records nothing.
        flow.run(SEED, {"Button": "b0", "Card": "c0"}, branch=DEFAULT_BRANCH, purpose=RunPurpose.OBSERVE)
        assert _approvals(repo) == [(1, "b1", "b0", "b0", BaselineApprovalState.OPEN, "")]

        git.open_pull_request(1, git.commit("p1b", "p1a"))
        second = flow.run("p1b", {"Button": "b1", "Card": "c0"}, branch="feat-1", pr_number=1)
        assert gating.count_gating(second) == 0
        assert len(_approvals(repo)) == 1

        queue = _queue_run(flow, git, "q1", "p1b", {"Button": "b1", "Card": "c0"})
        assert _drift(queue) == (0, 0, 0)

        git.merge(1, "m1")
        ledger_advance.advance(repo)

        assert _approvals(repo) == [(1, "b1", "b0", "b0", BaselineApprovalState.PROMOTED, "reproduced")]
        assert _ledger(repo) == {"Button": "b1", "Card": "c0"}
        default = flow.run("m1", {"Button": "b1", "Card": "c0"}, branch=DEFAULT_BRANCH, purpose=RunPurpose.OBSERVE)
        assert _drift(default) == (0, 0, 0)

    def test_queue_run_that_renders_the_old_baseline_voids_the_approval(self, repo, git, flow, finalize) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        finalize(flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="feat-1", pr_number=1))

        queue = _queue_run(flow, git, "q1", "p1a", {"Button": "b0", "Card": "c0"})
        assert _drift(queue) == (0, 0, 0)

        git.merge(1, "m1")
        ledger_advance.advance(repo)

        assert _approvals(repo) == [(1, "b1", "b0", "b0", BaselineApprovalState.VOIDED, "not_reproduced")]
        assert _ledger(repo) == {"Button": "b0", "Card": "c0"}

    def test_approval_over_a_baseline_another_merge_moved_no_longer_applies(self, repo, git, flow, finalize) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        git.open_pull_request(2, git.commit("p2a", SEED))
        finalize(flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="feat-1", pr_number=1))
        finalize(flow.run("p2a", {"Button": "b2", "Card": "c0"}, branch="feat-2", pr_number=2))
        git.merge(1, "m1")
        ledger_advance.advance(repo)
        assert _ledger(repo) == {"Button": "b1", "Card": "c0"}

        git.open_pull_request(2, git.commit("p2b", "m1", "p2a"))
        rebased = flow.run("p2b", {"Button": "b2", "Card": "c0"}, branch="feat-2", pr_number=2)

        button = rebased.snapshots.get(identifier="Button")
        assert (button.result, button.baseline_hash) == ("changed", "b1")
        assert gating.count_gating(rebased) == 1
        record = record_for_run(rebased)
        assert record is not None and record.candidate_approval_ids == ()
        assert _approvals(repo)[1][4] == BaselineApprovalState.OPEN

    def test_stack_lands_parent_first_and_ends_at_the_child_picture(self, repo, git, flow, finalize) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        finalize(flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="parent", pr_number=1))
        git.open_pull_request(2, git.commit("p2a", "p1a"))
        child = flow.run("p2a", {"Button": "b2", "Card": "c0"}, branch="child", pr_number=2)
        assert child.snapshots.get(identifier="Button").baseline_hash == "b1"
        finalize(child)

        queue = _queue_run(flow, git, "q1", "p2a", {"Button": "b2", "Card": "c0"})
        assert _drift(queue) == (0, 0, 0)

        git.merge(1, "m1")
        ledger_advance.advance(repo)
        git.merge(2, "m2")
        ledger_advance.advance(repo)

        # The tip rendered the child's picture, so the parent's picture never becomes a baseline.
        assert _approvals(repo) == [
            (1, "b1", "b0", "b0", BaselineApprovalState.VOIDED, "not_reproduced"),
            (2, "b2", "b0", "b1", BaselineApprovalState.PROMOTED, "reproduced"),
        ]
        assert _ledger(repo) == {"Button": "b2", "Card": "c0"}

    @pytest.mark.parametrize(
        "child_approved_after_parent",
        [
            pytest.param(False, id="child_approved_before_parent_approval"),
            pytest.param(True, id="child_approved_after_parent_approval"),
        ],
    )
    def test_stack_child_run_before_parent_approval_passes_the_queue_and_lands_its_picture(
        self, repo, git, flow, finalize, child_approved_after_parent
    ) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        git.open_pull_request(2, git.commit("p2a", "p1a"))
        child = flow.run("p2a", {"Button": "b2", "Card": "c0"}, branch="child", pr_number=2)
        if not child_approved_after_parent:
            finalize(child)
        finalize(flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="parent", pr_number=1))
        if child_approved_after_parent:
            finalize(child)
        assert _approvals(repo) == [
            (1, "b1", "b0", "b0", BaselineApprovalState.OPEN, ""),
            (2, "b2", "b0", "b0", BaselineApprovalState.OPEN, ""),
        ]

        queue = _queue_run(flow, git, "q1", "p2a", {"Button": "b2", "Card": "c0"})
        assert _drift(queue) == (0, 0, 0)
        record = record_for_run(queue)
        assert record is not None and record.conflicts == {}

        git.merge(1, "m1")
        ledger_advance.advance(repo)
        git.merge(2, "m2")
        ledger_advance.advance(repo)

        assert _approvals(repo) == [
            (1, "b1", "b0", "b0", BaselineApprovalState.VOIDED, "not_reproduced"),
            (2, "b2", "b0", "b0", BaselineApprovalState.PROMOTED, "reproduced"),
        ]
        assert _ledger(repo) == {"Button": "b2", "Card": "c0"}

    def test_a_merge_of_the_same_story_turns_the_other_approval_red_until_a_revert(
        self, repo, git, flow, finalize, django_capture_on_commit_callbacks
    ) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        git.open_pull_request(2, git.commit("p2a", SEED))
        finalize(flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="feat-1", pr_number=1))
        finalize(flow.run("p2a", {"Button": "b2", "Card": "c0"}, branch="feat-2", pr_number=2))
        assert _last_status(flow, "p2a") == ("success", "Visual changes approved")

        git.merge(1, "m1")
        with django_capture_on_commit_callbacks(using=WRITER_DB, execute=True):
            ledger_advance.advance(repo)

        assert _last_status(flow, "p2a") == (
            "failure",
            "Baseline changed after approval: 1 snapshot. Update the branch and review again",
        )

        git.open_pull_request(3, git.commit("p3a", "m1"))
        finalize(flow.run("p3a", {"Button": "b0", "Card": "c0"}, branch="revert-1", pr_number=3))
        git.merge(3, "m3")
        with django_capture_on_commit_callbacks(using=WRITER_DB, execute=True):
            ledger_advance.advance(repo)

        assert _ledger(repo)["Button"] == "b0"
        assert _last_status(flow, "p2a") == ("success", "Visual changes approved")

    def test_a_stack_child_stays_green_when_its_parent_lands(
        self, repo, git, flow, finalize, django_capture_on_commit_callbacks
    ) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        finalize(flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="parent", pr_number=1))
        git.open_pull_request(2, git.commit("p2a", "p1a"))
        finalize(flow.run("p2a", {"Button": "b2", "Card": "c0"}, branch="child", pr_number=2))
        flow.statuses.reset_mock()

        git.merge(1, "m1")
        with django_capture_on_commit_callbacks(using=WRITER_DB, execute=True):
            ledger_advance.advance(repo)

        assert _ledger(repo)["Button"] == "b1"
        assert _last_status(flow, "p2a") == ("success", "Visual changes approved")

    @pytest.mark.parametrize(
        ("between_hash", "top_ledger_base_hash"),
        [
            pytest.param("b9", "b0", id="an_unrelated_pull_request_lands_another_picture"),
            pytest.param("b0", "g1", id="a_revert_of_the_bottom_layer_lands"),
        ],
    )
    def test_a_landing_between_the_queue_run_and_the_stack_landing_conflicts_the_stack_top(
        self, repo, git, flow, between_hash, top_ledger_base_hash
    ) -> None:
        git.open_pull_request(1, git.commit("g1a", SEED))
        approve(repo, 1, "Button", "g1", commit_sha="g1a")
        _queue_run(flow, git, "q1", "g1a", {"Button": "g1", "Card": "c0"})
        git.merge(1, "m1", squash=True)
        ledger_advance.advance(repo)

        git.open_pull_request(2, git.commit("p2a", "g1a"))
        git.open_pull_request(3, git.commit("c3a", "p2a"))
        middle = approve(repo, 2, "Button", "b1", effective_base_hash="g1", commit_sha="p2a")
        top = approve(
            repo,
            3,
            "Button",
            "b2",
            ledger_base_hash=top_ledger_base_hash,
            effective_base_hash="b1",
            base_approval=middle,
            commit_sha="c3a",
        )
        batch = _queue_run(flow, git, "q2", "c3a", {"Button": "b2", "Card": "c0"})
        assert _drift(batch) == (0, 0, 0)

        git.open_pull_request(4, git.commit("u4a", "m1"))
        approve(repo, 4, "Button", between_hash, ledger_base_hash="g1", commit_sha="u4a")
        _queue_run(flow, git, "q3", "u4a", {"Button": between_hash, "Card": "c0"})
        git.merge(4, "m2", squash=True)
        ledger_advance.advance(repo)
        git.merge(2, "m3", squash=True)
        git.merge(3, "m4", squash=True)
        ledger_advance.advance(repo)

        top.refresh_from_db()
        assert top.state == BaselineApprovalState.CONFLICTED
        assert _ledger(repo)["Button"] == between_hash

    def test_a_quarantined_queue_run_does_not_land_an_approval_over_a_moved_baseline(self, repo, git, flow) -> None:
        git.open_pull_request(1, git.commit("x1a", SEED))
        stale = approve(repo, 1, "Button", "b1", commit_sha="x1a")
        git.open_pull_request(2, git.commit("y2a", SEED))
        approve(repo, 2, "Button", "b2", commit_sha="y2a")
        _queue_run(flow, git, "q1", "y2a", {"Button": "b2", "Card": "c0"})
        git.merge(2, "m1", squash=True)
        ledger_advance.advance(repo)

        QuarantinedIdentifier.objects.create(
            repo=repo, team_id=repo.team_id, identifier="Button", run_type=RunType.STORYBOOK, reason="flaky"
        )
        queue = _queue_run(flow, git, "q2", "x1a", {"Button": "b1", "Card": "c0"})
        assert _drift(queue) == (0, 0, 0)
        git.merge(1, "m2", squash=True)
        ledger_advance.advance(repo)

        stale.refresh_from_db()
        assert stale.state == BaselineApprovalState.CONFLICTED
        assert _ledger(repo)["Button"] == "b2"

    def test_a_stack_top_the_queue_run_left_out_of_its_overlay_does_not_land_over_a_moved_baseline(
        self, repo, git, flow
    ) -> None:
        git.open_pull_request(1, git.commit("g1a", SEED))
        approve(repo, 1, "Button", "g1", commit_sha="g1a")
        _queue_run(flow, git, "q1", "g1a", {"Button": "g1", "Card": "c0"})
        git.merge(1, "m1", squash=True)
        ledger_advance.advance(repo)

        git.open_pull_request(2, git.commit("p2a", "g1a"))
        git.open_pull_request(3, git.commit("c3a", "p2a"))
        git.open_pull_request(4, git.commit("x4a", "m1"))
        approve(repo, 2, "Button", "b1", effective_base_hash="g1", commit_sha="p2a")
        top = approve(repo, 3, "Button", "b2", effective_base_hash="b1", commit_sha="c3a")
        approve(repo, 4, "Button", "b9", ledger_base_hash="g1", commit_sha="x4a")
        # The render passes against the ledger only through a toleration, because the top layer and the
        # unrelated pull request conflict and leave the story out of the overlay.
        for baseline_hash in ("g1", "b2"):
            ToleratedHash.objects.create(
                repo=repo, team_id=repo.team_id, identifier="Button", baseline_hash=baseline_hash, alternate_hash="t1"
            )
        git.commit("q2", git.head, "c3a", "x4a")
        batch = flow.run("q2", {"Button": "t1", "Card": "c0"}, branch="trunk-merge/q2", purpose=RunPurpose.OBSERVE)
        record = record_for_run(batch)
        assert record is not None and record.conflicts == {"Button": (3, 4)}
        assert _drift(batch) == (0, 0, 0)

        git.merge(2, "m2", squash=True)
        git.merge(3, "m3", squash=True)
        ledger_advance.advance(repo)

        top.refresh_from_db()
        assert top.state == BaselineApprovalState.CONFLICTED
        assert _ledger(repo)["Button"] == "g1"

    def test_a_landing_after_a_seed_conflicts_the_stack_top_the_queue_run_applied(self, repo, git, flow) -> None:
        git.open_pull_request(1, git.commit("g1a", SEED))
        approve(repo, 1, "Button", "g1", commit_sha="g1a")
        _queue_run(flow, git, "q1", "g1a", {"Button": "g1", "Card": "c0"})
        git.merge(1, "m1", squash=True)
        ledger_advance.advance(repo)

        git.open_pull_request(2, git.commit("p2a", "g1a"))
        git.open_pull_request(3, git.commit("c3a", "p2a"))
        approve(repo, 2, "Button", "b1", effective_base_hash="g1", commit_sha="p2a")
        top = approve(repo, 3, "Button", "b2", effective_base_hash="b1", commit_sha="c3a")
        batch = _queue_run(flow, git, "q2", "c3a", {"Button": "b2", "Card": "c0"})
        assert _drift(batch) == (0, 0, 0)

        # The seed starts the positions again, so the next landing reuses the batch's merge-base position.
        ledger.seed_from_ledger(repo, "m1")
        git.open_pull_request(4, git.commit("u4a", "m1"))
        approve(repo, 4, "Button", "b9", ledger_base_hash="g1", commit_sha="u4a")
        _queue_run(flow, git, "q3", "u4a", {"Button": "b9", "Card": "c0"})
        git.merge(4, "m2", squash=True)
        ledger_advance.advance(repo)
        git.merge(2, "m3", squash=True)
        git.merge(3, "m4", squash=True)
        ledger_advance.advance(repo)

        top.refresh_from_db()
        assert top.state == BaselineApprovalState.CONFLICTED
        assert _ledger(repo)["Button"] == "b9"

    def test_a_stack_top_turns_red_when_the_middle_layer_approval_it_counts_through_is_superseded(
        self, repo, git, flow, finalize
    ) -> None:
        git.open_pull_request(1, git.commit("g1a", SEED))
        finalize(flow.run("g1a", {"Button": "g1", "Card": "c0"}, branch="bottom", pr_number=1))
        _queue_run(flow, git, "q1", "g1a", {"Button": "g1", "Card": "c0"})
        git.merge(1, "m1", squash=True)
        ledger_advance.advance(repo)

        git.open_pull_request(2, git.commit("p2a", "g1a"))
        finalize(flow.run("p2a", {"Button": "b1", "Card": "c0"}, branch="middle", pr_number=2))
        git.open_pull_request(3, git.commit("c3a", "p2a"))
        finalize(flow.run("c3a", {"Button": "b2", "Card": "c0"}, branch="top", pr_number=3))
        assert _last_status(flow, "c3a") == ("success", "Visual changes approved")

        git.open_pull_request(2, git.commit("p2b", "p2a"))
        finalize(flow.run("p2b", {"Button": "b9", "Card": "c0"}, branch="middle", pr_number=2))

        assert _last_status(flow, "c3a")[0] != "success"

    def test_a_merge_that_resolves_late_under_the_queue_run_conflicts_the_stack_top(self, repo, git, flow) -> None:
        git.open_pull_request(1, git.commit("g1a", SEED))
        approve(repo, 1, "Button", "g1", commit_sha="g1a")
        _queue_run(flow, git, "q1", "g1a", {"Button": "g1", "Card": "c0"})
        git.merge(1, "m1", squash=True)
        ledger_advance.advance(repo)

        git.open_pull_request(4, git.commit("u4a", "m1"))
        approve(repo, 4, "Button", "b9", ledger_base_hash="g1", commit_sha="u4a")
        _queue_run(flow, git, "q2", "u4a", {"Button": "b9", "Card": "c0"})
        # GitHub lists the merge commit before it shows the pull request as merged, so the commit stays unresolved.
        git.merge(4, "m2", squash=True, shown_as_merged=False)
        ledger_advance.advance(repo)
        assert _ledger(repo)["Button"] == "g1"

        git.open_pull_request(2, git.commit("p2a", "g1a"))
        git.open_pull_request(3, git.commit("c3a", "p2a"))
        approve(repo, 2, "Button", "b1", effective_base_hash="g1", commit_sha="p2a")
        top = approve(repo, 3, "Button", "b2", effective_base_hash="b1", commit_sha="c3a")
        batch = _queue_run(flow, git, "q3", "c3a", {"Button": "b2", "Card": "c0"})
        assert _drift(batch) == (0, 0, 0)

        git.show_as_merged(4, "m2")
        ledger_advance.advance(repo)
        assert _ledger(repo)["Button"] == "b9"
        git.merge(2, "m3", squash=True)
        git.merge(3, "m4", squash=True)
        ledger_advance.advance(repo)

        top.refresh_from_db()
        assert top.state == BaselineApprovalState.CONFLICTED
        assert _ledger(repo)["Button"] == "b9"


@pytest.fixture
def reopen(user, django_capture_on_commit_callbacks):
    def reopen(run: Run) -> Run:
        with django_capture_on_commit_callbacks(using=WRITER_DB, execute=True):
            return reopen_logic.reopen_run(run.id, user.id, team_id=run.team_id, via=DecisionChannel.WEB)

    return reopen


def _decide(run: Run, user, action: DecisionAction, **fields) -> None:
    request = approvals.DecisionRequest(identifier="Button", **fields)
    approvals.decide(run.id, user.id, action, [request], via=DecisionChannel.WEB, team_id=run.team_id)


def _stale(run: Run) -> tuple[int, bool]:
    detail = api.get_run(run.id, team_id=run.team_id)
    return detail.stale_approval_count, detail.stale_approvals_block_finalize


@pytest.mark.django_db(databases=PRODUCT_DATABASES)
class TestReopen:
    @pytest.mark.parametrize("change_decision", [False, True], ids=["same_decisions", "reject_then_accept_again"])
    def test_a_reopened_run_waits_for_a_finalize_and_records_the_approval_again(
        self, repo, git, flow, finalize, reopen, user, change_decision
    ) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        run = flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="feat-1", pr_number=1)
        finalize(run)

        reopened = reopen(run)

        assert (reopened.approved, reopened.review_decision, reopened.approved_by_id) == (False, "pending", None)
        assert [(entry["by"], entry["via"]) for entry in reopened.metadata["reopened"]] == [(user.id, "web")]
        assert list(BaselineApproval.objects.filter(repo=repo).values_list("state", "detail")) == [
            (BaselineApprovalState.SUPERSEDED, baseline_approvals.DETAIL_REOPENED)
        ]
        assert _last_status(flow, "p1a") == ("failure", "1 change accepted. Finalize the run to pass")
        assert _stale(run) == (0, False)

        if change_decision:
            _decide(run, user, DecisionAction.REJECT, new_hash="b1", reason="Too blue")
            with pytest.raises(errors.RunNotFullyResolvedError):
                approvals.finalize_run(run_id=run.id, user_id=user.id)
            _decide(run, user, DecisionAction.ACCEPT, new_hash="b1")
        finalize(run)

        assert _approvals(repo) == [
            (1, "b1", "b0", "b0", BaselineApprovalState.SUPERSEDED, ""),
            (1, "b1", "b0", "b0", BaselineApprovalState.OPEN, ""),
        ]
        assert _last_status(flow, "p1a") == ("success", "Visual changes approved")

        reopen(run)
        assert _last_status(flow, "p1a") == ("failure", "1 change accepted. Finalize the run to pass")

    def test_a_reopened_run_over_an_earlier_approval_of_its_pull_request_stays_fresh_and_lands(
        self, repo, git, flow, finalize, reopen
    ) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        finalize(flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="feat-1", pr_number=1))
        git.open_pull_request(1, git.commit("p1b", "p1a"))
        head = flow.run("p1b", {"Button": "b2", "Card": "c0"}, branch="feat-1", pr_number=1)
        assert head.snapshots.get(identifier="Button").baseline_hash == "b1"
        finalize(head)

        reopen(head)

        assert _stale(head) == (0, False)
        finalize(head)
        assert _stale(head) == (0, False)
        assert _last_status(flow, "p1b") == ("success", "Visual changes approved")

        _queue_run(flow, git, "q1", "p1b", {"Button": "b2", "Card": "c0"})
        git.merge(1, "m1")
        ledger_advance.advance(repo)
        assert _ledger(repo)["Button"] == "b2"

    def test_a_change_tolerated_after_a_reopen_still_rests_on_the_earlier_approval_it_replaced(
        self, git, flow, finalize, reopen, team, user, django_capture_on_commit_callbacks
    ) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        finalize(flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="feat-1", pr_number=1))
        git.open_pull_request(1, git.commit("p1b", "p1a"))
        head = flow.run("p1b", {"Button": "b2", "Card": "c0"}, branch="feat-1", pr_number=1)
        finalize(head)
        reopen(head)

        button = head.snapshots.get(identifier="Button")
        with django_capture_on_commit_callbacks(using=WRITER_DB, execute=True):
            toleration.mark_snapshot_as_tolerated(head.id, button.id, user.id, team.id)

        assert _stale(head)[0] == 1
        assert _last_status(flow, "p1b")[0] == "failure"

    def test_a_stack_child_goes_red_on_a_reopen_of_its_parent_and_green_on_the_next_finalize(
        self, git, flow, finalize, reopen
    ) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        parent = flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="parent", pr_number=1)
        finalize(parent)
        git.open_pull_request(2, git.commit("p2a", "p1a"))
        finalize(flow.run("p2a", {"Button": "b2", "Card": "c0"}, branch="child", pr_number=2))
        assert _last_status(flow, "p2a") == ("success", "Visual changes approved")

        reopen(parent)
        assert _last_status(flow, "p2a")[0] == "failure"

        finalize(parent)
        assert _last_status(flow, "p2a") == ("success", "Visual changes approved")

    def test_a_queue_run_that_counted_an_approval_reopened_under_it_fails(
        self, repo, git, flow, finalize, mocker, django_capture_on_commit_callbacks
    ) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        finalize(flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="feat-1", pr_number=1))
        resolve = baseline_resolution.resolve

        def resolve_then_reopen(run, rendered):
            resolved = resolve(run, rendered)
            BaselineApproval.objects.filter(repo=repo, pr_number=1).update(
                state=BaselineApprovalState.SUPERSEDED, detail=baseline_approvals.DETAIL_REOPENED
            )
            return resolved

        mocker.patch.object(baseline_resolution, "resolve", side_effect=resolve_then_reopen)

        with django_capture_on_commit_callbacks(using=WRITER_DB, execute=True):
            queue = _queue_run(flow, git, "q1", "p1a", {"Button": "b1", "Card": "c0"})

        assert (queue.status, queue.error_message) == (RunStatus.FAILED, runs.REOPENED_APPROVAL_MESSAGE)
        assert _last_status(flow, "q1")[0] == "error"

    def test_a_toleration_waits_for_a_reopen_of_the_finalized_head(
        self, git, flow, finalize, reopen, team, user
    ) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        run = flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="feat-1", pr_number=1)
        finalize(run)
        snapshot = run.snapshots.get(identifier="Button")

        with pytest.raises(errors.RunFinalizedError):
            toleration.mark_snapshot_as_tolerated(run.id, snapshot.id, user.id, team.id)

        reopen(run)
        toleration.mark_snapshot_as_tolerated(run.id, snapshot.id, user.id, team.id)
        assert run.snapshots.get(identifier="Button").review_state == ReviewState.TOLERATED

        finalize(run)
        assert _last_status(flow, "p1a")[0] == "success"
        assert _stale(run) == (0, False)

    @pytest.mark.parametrize(
        ("merged_after_reopen", "finalized_again", "ledger_button", "states"),
        [
            (False, False, "b1", [BaselineApprovalState.PROMOTED]),
            (True, False, "b0", [BaselineApprovalState.SUPERSEDED]),
            (True, True, "b1", [BaselineApprovalState.SUPERSEDED, BaselineApprovalState.PROMOTED]),
        ],
        ids=["reopen_committed_after_the_merge", "reopened_before_the_merge", "reopened_and_finalized_again"],
    )
    def test_a_merge_lands_the_approvals_that_were_valid_when_it_merged(
        self, repo, git, flow, finalize, reopen, merged_after_reopen, finalized_again, ledger_button, states
    ) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        run = flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="feat-1", pr_number=1)
        finalize(run)
        reopen(run)
        if finalized_again:
            finalize(run)
        reopened_at = BaselineApproval.objects.get(repo=repo, detail=baseline_approvals.DETAIL_REOPENED).resolved_at
        assert reopened_at is not None

        offset = timedelta(minutes=5) if merged_after_reopen else -timedelta(seconds=1)
        git.merge(1, "m1", merged_at=reopened_at + offset)
        ledger_advance.advance(repo)

        assert _ledger(repo)["Button"] == ledger_button
        assert (
            list(BaselineApproval.objects.filter(repo=repo).order_by("approved_at").values_list("state", flat=True))
            == states
        )

    def test_a_merge_that_starts_before_the_fence_refuses_the_reopen_and_keeps_its_approvals(
        self, repo, git, flow, finalize, reopen
    ) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        run = flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="feat-1", pr_number=1)
        finalize(run)

        def merge_while_the_fence_posts(repo, commit_sha, *, context, state, description, target_url):
            if description == reopen_logic.FENCE_DESCRIPTION:
                assert (commit_sha, state) == ("p1a", "failure")
                git.merge(1, "m1")
            return ci_status.StatusPost.POSTED

        flow.statuses.side_effect = merge_while_the_fence_posts

        with pytest.raises(errors.DecisionRefusedError) as refused:
            reopen(run)

        assert refused.value.code == "pr_closed"
        assert _last_status(flow, "p1a") == ("success", "Visual changes approved")
        ledger_advance.advance(repo)
        assert _ledger(repo)["Button"] == "b1"

    @pytest.mark.parametrize(
        ("setup", "code"),
        [
            ("not_finalized", "not_finalized"),
            ("pull_request_closed", "pr_closed"),
            ("pull_request_merged", "pr_closed"),
            ("newer_push", "not_head_run"),
            ("queue_branch", "in_merge_queue"),
            ("queue_run", "in_merge_queue"),
            ("approval_landed", "already_landed"),
            ("ledger_has_the_merge", "already_landed"),
            ("approval_voided", "approvals_closed"),
            ("shadow_mode", "not_ledger_mode"),
            ("ci_job_gate", "not_status_gate"),
            ("github_silent", "github_unavailable"),
            ("fence_refused", "github_unavailable"),
        ],
    )
    def test_reopen_refuses_where_the_approvals_may_already_be_landing(
        self, repo, git, flow, finalize, reopen, setup, code
    ) -> None:
        git.open_pull_request(1, git.commit("p1a", SEED))
        run = flow.run("p1a", {"Button": "b1", "Card": "c0"}, branch="feat-1", pr_number=1)
        if setup != "not_finalized":
            finalize(run)
        rows = BaselineApproval.objects.filter(repo=repo, pr_number=1)
        if setup == "pull_request_closed":
            git.close_pull_request(1)
        elif setup == "pull_request_merged":
            git.show_as_merged(1, "m1")
        elif setup == "newer_push":
            git.open_pull_request(1, git.commit("p1b", "p1a"))
        elif setup == "queue_branch":
            git.queue_heads = [github_api.BranchHead(commit_sha="q1", pr_number=1)]
        elif setup == "queue_run":
            _queue_run(flow, git, "q1", "p1a", {"Button": "b1", "Card": "c0"})
        elif setup == "approval_landed":
            rows.update(state=BaselineApprovalState.PROMOTED)
        elif setup == "ledger_has_the_merge":
            BaselineCommit.objects.create(repo=repo, team_id=repo.team_id, position=1, commit_sha="m1", pr_number=1)
        elif setup == "approval_voided":
            rows.update(state=BaselineApprovalState.VOIDED)
        elif setup == "shadow_mode":
            set_baseline_mode(repo, BaselineMode.SHADOW)
        elif setup == "ci_job_gate":
            set_baseline_mode(repo, BaselineMode.LEDGER, status_gate=False)
        elif setup == "github_silent":
            git.pull_requests.pop(1)
        elif setup == "fence_refused":
            flow.statuses.return_value = ci_status.StatusPost.REFUSED
        states = list(rows.values_list("state", flat=True))

        with pytest.raises(errors.DecisionRefusedError) as refused:
            reopen(run)

        assert refused.value.code == code
        run.refresh_from_db()
        assert run.approved is (setup != "not_finalized")
        assert list(rows.values_list("state", flat=True)) == states
