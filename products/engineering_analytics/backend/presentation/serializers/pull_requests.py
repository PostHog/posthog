"""Payloads for PR-scoped reads: backlog cards, lists, lifecycle, logs, and cost."""

from rest_framework_dataclasses.serializers import DataclassSerializer

from products.engineering_analytics.backend.facade.contracts import (
    AttentionPullRequestList,
    Author,
    AuthorLLMSpendList,
    AuthorPRLLMSpend,
    BranchPRMatch,
    CICardSummary,
    CIFailureLogs,
    CIStatusRollup,
    LLMSpendCoverage,
    PRCostSummary,
    PRLifecycle,
    PRLifecycleEvent,
    PRLLMSpend,
    PullRequest,
    PullRequestList,
    PullRequestListItem,
    PushCISample,
    RunCost,
    WorkflowCost,
)
from products.engineering_analytics.backend.presentation.serializers._shared import (
    CIJobFailureLogSerializer,
    RepoRefSerializer,
)


class AuthorSerializer(DataclassSerializer):
    class Meta:
        dataclass = Author
        extra_kwargs = {
            "handle": {"help_text": "Login handle of the pull request author."},
            "display_name": {"help_text": "Human-readable name; equals the handle in v1."},
            "avatar_url": {"help_text": "URL of the author's avatar image."},
            "is_bot": {"help_text": "True if the author is a bot (handle ends in [bot] or is a known bot)."},
        }


class PullRequestSerializer(DataclassSerializer):
    author = AuthorSerializer(help_text="The pull request author.")
    repo = RepoRefSerializer(help_text="Repository the pull request belongs to.")

    class Meta:
        dataclass = PullRequest
        extra_kwargs = {
            "id": {"help_text": "GitHub pull request id."},
            "number": {"help_text": "Pull request number within the repository."},
            "title": {"help_text": "Pull request title."},
            "state": {"help_text": "Derived state: 'open', 'closed', or 'merged'."},
            "is_draft": {"help_text": "True if the pull request is a draft."},
            "created_at": {"help_text": "When the pull request was opened."},
            "merged_at": {"help_text": "When the pull request was merged, or null.", "allow_null": True},
            "closed_at": {"help_text": "When the pull request was closed, or null.", "allow_null": True},
        }


class PRLifecycleEventSerializer(DataclassSerializer):
    class Meta:
        dataclass = PRLifecycleEvent
        extra_kwargs = {
            "ci_engine": {"help_text": "CI execution engine; null when unknown."},
            "kind": {
                "help_text": "Event kind: opened, ready_for_review, converted_to_draft, ci_started, "
                "ci_finished, merged, or closed."
            },
            "at": {"help_text": "When the event occurred."},
            "detail": {
                "help_text": "Optional detail: workflow name and conclusion for CI events, the acting "
                "user's login for draft/ready transitions.",
                "allow_null": True,
            },
            "run_id": {
                "help_text": "GitHub Actions run id for ci_started/ci_finished events, null otherwise.",
                "allow_null": True,
            },
        }


class PRLifecycleSerializer(DataclassSerializer):
    pull_request = PullRequestSerializer(help_text="The pull request header.")
    events = PRLifecycleEventSerializer(many=True, help_text="Lifecycle events ordered by time.")

    class Meta:
        dataclass = PRLifecycle
        extra_kwargs = {
            "metric_quality": {
                "help_text": "Always 'partial': CI events only; reviews and comments are not yet available.",
            },
        }


class CIFailureLogsSerializer(DataclassSerializer):
    repo = RepoRefSerializer(help_text="Repository the pull request belongs to.")
    jobs = CIJobFailureLogSerializer(
        many=True, help_text="Failed CI jobs with their thinned failure logs, grouped by job."
    )

    class Meta:
        dataclass = CIFailureLogs
        extra_kwargs = {
            "pr_number": {"help_text": "Pull request number the failure logs are for."},
            "runs_attributed": {
                "help_text": "Workflow runs attributed to the PR (across all its pushes) that were searched for logs.",
            },
            "logs_available": {
                "help_text": "False when no failure logs were found: CI hasn't failed, the logs aged out of the "
                "short Logs retention, or a fork PR carries no run association to resolve.",
            },
            "truncated": {"help_text": "True when the overall line cap across all jobs was hit."},
        }


class WorkflowCostSerializer(DataclassSerializer):
    class Meta:
        dataclass = WorkflowCost
        extra_kwargs = {
            "workflow_name": {"help_text": "GitHub Actions workflow name this cost is for."},
            "billable_minutes": {"help_text": "Billable (self-hosted) minutes for this workflow within the scope."},
            "estimated_cost_usd": {
                "help_text": "Estimated dollar cost for this workflow, or null when nothing was costable.",
                "allow_null": True,
            },
            "costed_jobs": {"help_text": "Costed jobs for this workflow (billable Linux runner, finished)."},
            "unsettled_jobs": {"help_text": "Billable Linux jobs still queued/running for this workflow."},
            "excluded_jobs": {"help_text": "Provider-hosted/non-Linux jobs for this workflow, outside the estimate."},
        }


class RunCostSerializer(DataclassSerializer):
    class Meta:
        dataclass = RunCost
        extra_kwargs = {
            "ci_engine": {"help_text": "CI execution engine; null when unknown."},
            "run_id": {"help_text": "Integer run id this cost is for; unique only together with ci_engine."},
            "run_attempt": {"help_text": "Re-run attempt number; 1 for the first attempt."},
            "billable_minutes": {"help_text": "Billable (self-hosted) minutes for this run attempt."},
            "estimated_cost_usd": {
                "help_text": "Estimated dollar cost for this run attempt, or null when nothing was costable.",
                "allow_null": True,
            },
        }


class PRLLMSpendSerializer(DataclassSerializer):
    class Meta:
        dataclass = PRLLMSpend
        extra_kwargs = {
            "cost_usd": {
                "help_text": "Total agent LLM token cost in USD attributed to this PR "
                "(sum of $ai_total_cost_usd over the matched $ai_generation events).",
            },
            "input_tokens": {"help_text": "Total input (prompt) tokens across the attributed generations."},
            "output_tokens": {"help_text": "Total output (completion) tokens across the attributed generations."},
            "generations": {
                "help_text": "Number of $ai_generation events attributed to this PR by git branch ($ai_git_branch).",
            },
            "cache_read_input_tokens": {
                "help_text": "Total prompt tokens read from the provider's prompt cache across the attributed "
                "generations ($ai_cache_read_input_tokens). Not included in input_tokens.",
            },
            "cache_creation_input_tokens": {
                "help_text": "Total prompt tokens written to the provider's prompt cache across the attributed "
                "generations ($ai_cache_creation_input_tokens). Not included in input_tokens.",
            },
            "peak_context_tokens": {
                "help_text": "Largest prompt any single attributed generation sent: input plus cache read plus "
                "cache write tokens.",
            },
        }


class AuthorPRLLMSpendSerializer(DataclassSerializer):
    llm_spend = PRLLMSpendSerializer(
        allow_null=True,
        help_text="Agent LLM token spend attributed to this pull request, by the same rule as `pr_cost`, or null "
        "when no generation matched.",
    )

    class Meta:
        dataclass = AuthorPRLLMSpend
        extra_kwargs = {
            "number": {"help_text": "Pull request number."},
            "title": {"help_text": "Pull request title."},
            "state": {"help_text": "Pull request state: open, closed, or merged."},
            "head_branch": {"help_text": "The pull request's head branch, which attribution joins on."},
            "created_at": {"help_text": "When the pull request was opened."},
        }


class AuthorLLMSpendListSerializer(DataclassSerializer):
    items = AuthorPRLLMSpendSerializer(
        many=True,
        help_text="The author's pull requests active in the window, newest first, capped at `limit`. Each "
        "spend covers the pull request's whole attribution window, so it can include spend from before "
        "date_from.",
    )

    class Meta:
        dataclass = AuthorLLMSpendList
        extra_kwargs = {
            "truncated": {"help_text": "True when more pull requests matched than `limit`."},
            "limit": {"help_text": "Maximum number of pull requests returned in `items`."},
        }


class LLMSpendCoverageSerializer(DataclassSerializer):
    class Meta:
        dataclass = LLMSpendCoverage
        extra_kwargs = {
            "cost_usd": {
                "help_text": "Total cost in USD of the $ai_generation events stamped with this repository "
                "($ai_git_repo) in the window. Generations with no repository stamp are not counted.",
            },
            "attributed_cost_usd": {
                "help_text": "The part of cost_usd that the branch and session attribution credits to a pull "
                "request. A generation credited to several pull requests counts once.",
            },
            "generations": {"help_text": "Number of $ai_generation events in cost_usd."},
            "attributed_generations": {"help_text": "Number of $ai_generation events in attributed_cost_usd."},
        }


class PRCostSummarySerializer(DataclassSerializer):
    by_workflow = WorkflowCostSerializer(many=True, help_text="Same spend broken down per workflow.")
    by_run = RunCostSerializer(
        many=True, help_text="Same spend broken down per workflow run, keyed by (run_id, run_attempt)."
    )
    llm_spend = PRLLMSpendSerializer(
        required=False,
        allow_null=True,
        help_text="Agent LLM token spend attributed to this PR by git branch ($ai_git_branch), or null when "
        "no generation matched: independent of the CI cost figures, so it can be present even when "
        "jobs_available is false. The UI hides the row when null.",
    )

    class Meta:
        dataclass = PRCostSummary
        extra_kwargs = {
            "jobs_available": {
                "help_text": "False when the job-level source (github_workflow_jobs) isn't synced: every "
                "figure is then zero/null and the cost cards should be hidden.",
            },
            "billable_minutes": {
                "help_text": "Billable CI minutes: each costed (self-hosted) job's elapsed time, summed. "
                "Parallel jobs add up, so this is compute time spent, not wall-clock run duration.",
            },
            "estimated_cost_usd": {
                "help_text": "Estimated dollar cost, summed over jobs. A GitHub Actions job is priced per runner "
                "minute and tier, and a Depot CI job per vCPU-second. Null when no job was costable.",
                "allow_null": True,
            },
            "costed_jobs": {"help_text": "Jobs counted in the estimate (billable Linux runner, finished)."},
            "unsettled_jobs": {
                "help_text": "Billable Linux jobs still queued/running (no elapsed): excluded from the estimate.",
            },
            "excluded_jobs": {
                "help_text": "Jobs on provider-hosted (GitHub-hosted, free) or non-Linux runners: outside the estimate.",
            },
        }


class CIStatusRollupSerializer(DataclassSerializer):
    class Meta:
        dataclass = CIStatusRollup
        extra_kwargs = {
            "runs": {"help_text": "Distinct workflows run on the PR's head SHA."},
            "passing": {"help_text": "Latest runs that completed with conclusion 'success'."},
            "failing": {"help_text": "Latest runs that ended in failure, timeout, startup failure, or staleness."},
            "pending": {
                "help_text": "Latest runs not yet completed (queued or in progress), except runs that stopped reporting."
            },
            "inconclusive": {
                "help_text": "Latest runs without a pass-or-fail verdict: cancelled, skipped, neutral, action "
                "required, or stopped reporting. A run stops reporting when it has not completed and has had no "
                "update for a day. Together with the three counts above this covers every run, so a PR whose CI "
                "was entirely cancelled is not readable as passing."
            },
            "failing_workflows": {
                "help_text": "The workflow names behind `failing`, sorted - names what is failing instead of "
                "leaving a bare count."
            },
        }


class PushCISampleSerializer(DataclassSerializer):
    class Meta:
        dataclass = PushCISample
        extra_kwargs = {
            "head_sha": {"help_text": "Head commit SHA of this push (CI round)."},
            "started_at": {"help_text": "Earliest workflow-run start on this push."},
            "wall_seconds": {
                "help_text": "Wall-clock CI seconds for this push, from the earliest start to the latest completed "
                "end among runs that did CI work. A skipped run, or one that finishes in seconds without failing, "
                "sets neither end. Null until a run that did CI work completes.",
                "allow_null": True,
            },
            "failed": {
                "help_text": "True when any latest-per-workflow run on this push ended in a decisive failure.",
            },
            "pending": {
                "help_text": "True when any latest-per-workflow run on this push hasn't completed yet and hasn't "
                "stopped reporting. A run stops reporting after a day with no update."
            },
        }


class PullRequestListItemSerializer(DataclassSerializer):
    author = AuthorSerializer(help_text="The pull request author.")
    repo = RepoRefSerializer(help_text="Repository the pull request belongs to.")
    ci = CIStatusRollupSerializer(help_text="CI status from the latest workflow runs on the head SHA.")
    push_history = PushCISampleSerializer(
        many=True,
        help_text="This PR's CI rounds oldest-first, capped to the most recent pushes - one sample per "
        "push for the push-history sparkline. `pushes` stays the uncapped count.",
    )

    class Meta:
        dataclass = PullRequestListItem
        extra_kwargs = {
            "number": {"help_text": "Pull request number within the repository."},
            "title": {"help_text": "Pull request title."},
            "state": {"help_text": "Derived state: 'open', 'closed', or 'merged'."},
            "is_draft": {"help_text": "True if the pull request is a draft."},
            "created_at": {"help_text": "When the pull request was opened."},
            "merged_at": {"help_text": "When the pull request was merged, or null.", "allow_null": True},
            "open_to_merge_seconds": {
                "help_text": "Coarse open-to-merge time in seconds (merged_at - created_at; fuses draft and "
                "ready-for-review time). Null until merged.",
                "allow_null": True,
            },
            "ready_to_merge_seconds": {
                "help_text": "True ready-to-merge cycle time in seconds: merged_at minus the last observed "
                "ready_for_review transition (only the last draft/ready switch counts), or minus created_at "
                "for a merged PR verifiably never drafted. Null when unmerged or not observed (the PR's life "
                "isn't fully inside the synced issue-event window) - null never means zero.",
                "allow_null": True,
            },
            "labels": {"help_text": "GitHub label names on the pull request."},
            "pushes": {
                "help_text": "CI triggers attributed to this PR: distinct head SHAs across its workflow runs. "
                "Fork-PR runs are unattributed.",
            },
            "rerun_cycles": {
                "help_text": "Workflow runs attributed to this PR that were a 2nd+ attempt (a re-run).",
            },
            "estimated_cost_usd": {
                "help_text": "Estimated CI cost in USD summed over this PR's jobs (billable runners only). "
                "Null when nothing was costable or the job-level source isn't synced.",
                "allow_null": True,
            },
            "billable_minutes": {
                "help_text": "Billable (self-hosted) minutes summed over this PR's jobs. Null when the job "
                "source isn't synced.",
                "allow_null": True,
            },
        }


class PullRequestListSerializer(DataclassSerializer):
    items = PullRequestListItemSerializer(
        many=True, help_text="This page of pull requests, newest first, capped at `limit`."
    )

    class Meta:
        dataclass = PullRequestList
        extra_kwargs = {
            "truncated": {
                "help_text": "True when more pull requests match after this page; call again with `offset` "
                "increased by `limit` to read them. The aggregate counts in ci_cards can exceed `items`.",
            },
            "limit": {"help_text": "Maximum number of pull requests returned in `items`."},
        }


class AttentionPullRequestListSerializer(DataclassSerializer):
    items = PullRequestListItemSerializer(
        many=True, help_text="Open pull requests needing attention, failing CI first, then newest, capped at `limit`."
    )

    class Meta:
        dataclass = AttentionPullRequestList
        extra_kwargs = {
            "total": {
                "help_text": "Number of open pull requests needing attention, including the ones past the cap.",
            },
            "limit": {"help_text": "Maximum number of pull requests returned in `items`."},
        }


class BranchPRMatchSerializer(DataclassSerializer):
    class Meta:
        dataclass = BranchPRMatch
        extra_kwargs = {
            "repo": {"help_text": "Repository the pull request belongs to, as 'owner/name'."},
            "number": {"help_text": "Pull request number within the repository: pair with `repo` to link to it."},
            "title": {
                "help_text": "Pull request title, or null when the snapshot carries no title.",
                "allow_null": True,
            },
            "state": {
                "help_text": "Derived PR state ('open', 'closed', 'merged'), or null when the snapshot carries no state.",
                "allow_null": True,
            },
        }


class CICardSummarySerializer(DataclassSerializer):
    class Meta:
        dataclass = CICardSummary
        extra_kwargs = {
            "open_prs": {"help_text": "Count of open pull requests."},
            "repos": {"help_text": "Distinct repositories with at least one open pull request."},
            "stuck": {"help_text": "Open, non-draft, non-bot pull requests older than 7 days."},
            "failing_ci": {
                "help_text": "Open pull requests with at least one failing latest CI run. May lag until the "
                "workflow_run webhook settles late completions.",
            },
        }
