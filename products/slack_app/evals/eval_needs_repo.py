"""Which Slack mentions need the team's code, and which PostHog can answer without a repository?

Behind `slack-app-jev-needs-repo`, every mention from a person with a connected repository
reaches `classify_needs_repo_with_jev`, which asks Jev, a System One decision model, one
yes/no question. At or above `NEEDS_REPO_MIN_PROBABILITY` the run gets a repository.

A false yes clones a repository the run never reads. A false no starts the run without one,
and the agent clones mid-run, so tune the threshold toward no.

To run:
    hogli evals eval_needs_repo
    hogli evals eval_needs_repo --eval weekly_signups
"""

from __future__ import annotations

import asyncio

from products.posthog_ai.eval_harness.config import BaseEvalCase
from products.posthog_ai.eval_harness.harness.context import EvalContext
from products.posthog_ai.eval_harness.harness.requirements import SuiteKind
from products.posthog_ai.eval_harness.one_shot import OneShotEval
from products.slack_app.backend.services.slack_messages import SlackThreadMessage
from products.slack_app.backend.temporal.activities import classifiers
from products.slack_app.evals.offline_config import offline_suite
from products.slack_app.evals.scorers import NEEDS_REPO_KEY, NeedsRepoMatch

SUITE_KIND = SuiteKind.ONE_SHOT


def _needs_repo(needs_repo: bool) -> dict:
    return {NEEDS_REPO_KEY: {"needs_repo": needs_repo}}


CODE_CASES = [
    BaseEvalCase(
        name="fix_upload_bug",
        prompt="the upload button does nothing on Safari, can you fix it and open a PR?",
        expected=_needs_repo(True),
    ),
    BaseEvalCase(
        name="where_event_is_sent",
        prompt="which file sends the shared_folder_created event?",
        expected=_needs_repo(True),
    ),
    BaseEvalCase(
        name="flaky_test",
        prompt="test_invite_flow keeps failing in CI, is it flaky or did someone break it?",
        expected=_needs_repo(True),
    ),
    BaseEvalCase(
        name="explain_code",
        prompt="how does our billing retry logic decide when to give up?",
        expected=_needs_repo(True),
    ),
    BaseEvalCase(
        name="add_tracking",
        prompt="add a tracking call when someone renames a folder",
        expected=_needs_repo(True),
    ),
    BaseEvalCase(
        name="review_pr",
        prompt="can you review https://github.com/example-org/web-app/pull/42 for me?",
        expected=_needs_repo(True),
    ),
    # Asks how the team's own system behaves without saying "code".
    BaseEvalCase(
        name="own_job_behavior",
        prompt="why does the export job retry three times before it fails?",
        expected=_needs_repo(True),
    ),
    # Asks to track something new without naming an API, which reads like a data request.
    BaseEvalCase(
        name="start_tracking",
        prompt="can we start tracking an event when someone invites a teammate?",
        expected=_needs_repo(True),
    ),
    BaseEvalCase(
        name="stop_tracking",
        prompt="stop sending the page_scrolled event, it's too noisy",
        expected=_needs_repo(True),
    ),
]

# Asks about wrong behavior in the team's own app as a question, without naming code.
CODE_CASES += [
    BaseEvalCase(
        name="investigate_ui_glitch",
        prompt="can you look into why a blank tab shows up first when I open the settings page?",
        expected=_needs_repo(True),
    ),
    BaseEvalCase(
        name="investigate_wrong_behavior",
        prompt="investigate why the export button downloads an empty file for some users",
        expected=_needs_repo(True),
    ),
]

# Edits content that lives in a repository, or asks who owns code, without naming code.
CODE_CASES += [
    BaseEvalCase(
        name="handbook_edit",
        prompt="add a link to the new team page in the onboarding section of our handbook",
        expected=_needs_repo(True),
    ),
    BaseEvalCase(
        name="docs_removal",
        prompt="we removed the legacy exporter, find and remove the docs pages that still mention it",
        expected=_needs_repo(True),
    ),
    BaseEvalCase(
        name="code_ownership",
        prompt="which team owns the billing service code?",
        expected=_needs_repo(True),
    ),
]

# A short instruction whose subject is earlier in the thread.
CODE_CASES += [
    BaseEvalCase(
        name="thread_fix_it",
        prompt="fix it",
        metadata={"thread": [("dana", "the date picker on our billing page shows the wrong month after midnight UTC")]},
        expected=_needs_repo(True),
    ),
    BaseEvalCase(
        name="thread_yes_do_it",
        prompt="yes, can you do it?",
        metadata={
            "thread": [
                ("sam", "our CSV importer just stops when an upload fails halfway, we could retry the failed part"),
                ("dana", "agreed, that would help a lot"),
            ]
        },
        expected=_needs_repo(True),
    ),
    BaseEvalCase(
        name="thread_investigate_bug",
        prompt="investigate",
        metadata={"thread": [("dana", "customers on Safari say the invite button in our app does nothing")]},
        expected=_needs_repo(True),
    ),
]

DATA_CASES = [
    BaseEvalCase(name="weekly_signups", prompt="how many people signed up last week?", expected=_needs_repo(False)),
    BaseEvalCase(
        name="funnel_drop",
        prompt="why did signup to first upload conversion drop yesterday?",
        expected=_needs_repo(False),
    ),
    BaseEvalCase(
        name="flag_rollout",
        prompt="is the new-onboarding flag rolled out to everyone yet?",
        expected=_needs_repo(False),
    ),
    BaseEvalCase(
        name="error_count",
        prompt="are there more errors on the file upload page since this morning?",
        expected=_needs_repo(False),
    ),
    BaseEvalCase(
        name="build_dashboard",
        prompt="make me a dashboard with WAU, retention and the activation funnel",
        expected=_needs_repo(False),
    ),
    BaseEvalCase(
        name="watch_replays",
        prompt="find a few recordings of people who gave up on checkout",
        expected=_needs_repo(False),
    ),
    BaseEvalCase(
        name="how_to_use_posthog",
        prompt="how do I set up a survey that only shows to paying users?",
        expected=_needs_repo(False),
    ),
    # Names a page of the team's app, but the answer is in error tracking.
    BaseEvalCase(
        name="errors_on_own_page",
        prompt="why does our checkout page throw so many errors today?",
        expected=_needs_repo(False),
    ),
    # Tracking that PostHog can set up without code.
    BaseEvalCase(
        name="track_without_code",
        prompt="can I track clicks on the pricing button without code, like with an action?",
        expected=_needs_repo(False),
    ),
    # Creates a PostHog resource, which reads like building something.
    BaseEvalCase(
        name="set_up_scout",
        prompt="make a scout that checks every morning for accounts at risk of churning and posts them here",
        expected=_needs_repo(False),
    ),
    BaseEvalCase(
        name="set_up_alert",
        prompt="alert this channel when daily signups drop below half of last week's average",
        expected=_needs_repo(False),
    ),
    # Names an issue or a pull request, but asks only about its details.
    BaseEvalCase(
        name="who_opened_issue",
        prompt="who opened issue #318 in our web-app repo, and is it still open?",
        expected=_needs_repo(False),
    ),
    BaseEvalCase(
        name="pr_merge_status",
        prompt="did the pull request that renames the billing page get merged yet?",
        expected=_needs_repo(False),
    ),
    # Lists pull requests, which GitHub answers without the code.
    BaseEvalCase(
        name="list_open_prs",
        prompt="list my open pull requests by status, easiest to merge first",
        expected=_needs_repo(False),
    ),
    BaseEvalCase(
        name="prs_merged_this_week",
        prompt="which pull requests did the team merge this week?",
        expected=_needs_repo(False),
    ),
    # A short reply that continues a data question.
    BaseEvalCase(
        name="thread_follow_up_data",
        prompt="and the week before?",
        metadata={"thread": [("dana", "how many workspaces upgraded to the paid plan last week?")]},
        expected=_needs_repo(False),
    ),
    BaseEvalCase(
        name="thread_investigate_metric",
        prompt="investigate",
        metadata={"thread": [("sam", "signups on the weekly dashboard dropped by half yesterday")]},
        expected=_needs_repo(False),
    ),
    BaseEvalCase(name="thanks", prompt="thanks, that's perfect!", expected=_needs_repo(False)),
]


async def eval_needs_repo(ctx: EvalContext) -> None:
    async def task(case: BaseEvalCase, task_ctx: EvalContext) -> dict:
        model = classifiers.NEEDS_REPO_DECISION_MODEL
        if task_ctx.demo_data is None:
            return {"decision_model": model, "needs_repo": None, "error": "No demo data team to bill the call to"}
        try:
            # Sync and blocking on the gateway, so off the event loop.
            verdict = await asyncio.to_thread(
                classifiers.classify_needs_repo_with_jev,
                case.prompt,
                [
                    *(SlackThreadMessage(user=user, text=text) for user, text in case.metadata.get("thread", [])),
                    SlackThreadMessage(user="U1", text=case.prompt),
                ],
                routing_rules=[],
                team_id=task_ctx.demo_data.master_team_id,
                distinct_id=None,
            )
        except Exception as error:
            return {"decision_model": model, "needs_repo": None, "error": f"{type(error).__name__}: {error}"}
        return {
            "decision_model": model,
            "needs_repo": verdict.needs_repo,
            "probability": verdict.probability,
            "last_message": f"{model}: needs_repo={verdict.needs_repo} ({verdict.probability:.2f})",
        }

    await OneShotEval(
        experiment_name="slack-app-needs-repo",
        offline_suite=offline_suite(
            "slack_app/eval_needs_repo::eval_needs_repo",
            metrics=[NEEDS_REPO_KEY],
            suite_kind=SUITE_KIND,
        ),
        cases=[*CODE_CASES, *DATA_CASES],
        scorers=[NeedsRepoMatch()],
        task=task,
        ctx=ctx,
    )
