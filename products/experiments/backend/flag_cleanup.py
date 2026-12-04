"""Decide how to tidy up an experiment's feature-flag code, and build the agent's cleanup prompt.

Pure logic shared by the manual command and (later) the automatic experiment-end trigger:
from an experiment's outcome and its flag variants, pick which variant's code path to keep,
then render the instructions handed to the coding agent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from posthog.dataclasses import frozen

from products.feature_flags.backend.facade.sdk_calls import FLAG_SDK_CALLS

if TYPE_CHECKING:
    from products.experiments.backend.models.experiment import Experiment


CONCLUSION_LABELS = {
    "won": "won",
    "lost": "lost",
    "inconclusive": "inconclusive",
    "stopped_early": "stopped early",
    "invalid": "invalid",
}


@dataclass(frozen=True)
class CleanupPlan:
    keep_variant: str | None
    remove_variants: list[str]
    rationale: str
    confident: bool


def variant_keys(variants: list[dict]) -> list[str]:
    return [v["key"] for v in variants if v.get("key")]


def _fully_rolled_out_variant(variants: list[dict]) -> str | None:
    """After "ship a variant", the shipped variant sits at 100%. Return it if exactly one does."""
    at_100 = [v["key"] for v in variants if v.get("rollout_percentage") == 100 and v.get("key")]
    return at_100[0] if len(at_100) == 1 else None


def cleanup_plan(conclusion: str, variants: list[dict]) -> CleanupPlan:
    """Decide which variant's code path to keep, from the outcome and the flag's variants.

    A shipped variant (the one rolled out to 100%) is kept whatever the conclusion, because
    the flag already serves it and removing its code path would undo the release. With nothing
    shipped, a win falls back to the single non-control variant as a best guess, and every
    other outcome rolls back to the baseline ("control"). Anything uncertain is marked so the
    operator (and the PR) flag it for human review rather than guessing silently.
    """
    keys = variant_keys(variants)
    non_control = [k for k in keys if k != "control"]
    has_control = "control" in keys

    def plan(keep: str | None, rationale: str, confident: bool) -> CleanupPlan:
        return CleanupPlan(
            keep_variant=keep,
            remove_variants=[k for k in keys if k != keep],
            rationale=rationale,
            confident=confident,
        )

    shipped = _fully_rolled_out_variant(variants)
    if shipped:
        return plan(
            shipped,
            f'Variant "{shipped}" was shipped (100% rollout) when the experiment ended as {CONCLUSION_LABELS.get(conclusion, conclusion)}. Keep it as the new default.',
            True,
        )

    if conclusion == "won":
        if len(non_control) == 1:
            return plan(
                non_control[0],
                f'The experiment won but no variant is at 100% rollout. Best guess: keep the winning variant "{non_control[0]}". Confirm which variant you kept in the PR.',
                False,
            )
        return plan(
            None,
            "The experiment won, but the winning variant can't be determined automatically (more than one non-control variant). Decide per code site and explain your choice in the PR.",
            False,
        )

    keep = "control" if has_control else (keys[0] if keys else None)
    if conclusion in ("lost", "invalid"):
        return plan(
            keep,
            f'The experiment {CONCLUSION_LABELS.get(conclusion, conclusion)}. Roll back to the baseline: keep "{keep}" and remove the feature.',
            True,
        )
    return plan(
        keep,
        f'The experiment was {CONCLUSION_LABELS.get(conclusion, conclusion)}. Defaulting to the baseline "{keep}" — confirm this is the rollback you want.',
        False,
    )


@frozen
class CleanupPrompt:
    title: str
    description: str


def build_cleanup_prompt(
    experiment: Experiment, flag_key: str, plan: CleanupPlan, assignee_login: str | None = None
) -> CleanupPrompt:
    title = f"Clean up feature flag {flag_key} after experiment {experiment.id}"
    remove = ", ".join(f'"{k}"' for k in plan.remove_variants) or "(none)"
    keep_line = (
        f'- Keep the code path for variant "{plan.keep_variant}".'
        if plan.keep_variant
        else "- Keep the winning variant's code path (decide per site — see the note below)."
    )
    variants = ", ".join(variant_keys(experiment.feature_flag.variants or [])) or "(boolean / none)"
    assign_lines = (
        [
            f'After opening the pull request, assign it to the GitHub user "{assignee_login}", who ended the experiment: `gh pr edit --add-assignee {assignee_login}`.',
            "If that command fails, leave the pull request unassigned.",
        ]
        if assignee_login
        else []
    )

    description = "\n".join(
        [
            "Remove the scaffolding for a PostHog experiment feature flag that is no longer needed, and open a draft pull request.",
            "",
            f'Experiment: "{experiment.name}" (id {experiment.id})',
            f"Outcome: {CONCLUSION_LABELS.get(experiment.conclusion or '', experiment.conclusion or 'unknown')}",
            f'Feature flag key: "{flag_key}"',
            f"Flag variants: {variants}",
            "",
            "## What to change",
            f'Remove all references to the feature flag "{flag_key}" from this codebase and keep the correct code path.',
            keep_line,
            f"- Remove the code paths for variant(s): {remove}.",
            f'- Remove every check of the flag "{flag_key}" itself.',
            "",
            f"Why: {plan.rationale}",
            "",
            "## How to find the references",
            f'Search the repo for the flag key "{flag_key}" and for PostHog SDK calls that read flags, e.g.:',
            f"  {FLAG_SDK_CALLS}",
            "Cover every language used in the repo (JS/TS, Python, Go, Ruby, PHP, etc.).",
            "If the search finds no references to the flag at all, stop: do not open a pull request.",
            "Finish with a short note saying the codebase has no references to this flag, so the flag can simply be deleted in PostHog.",
            "",
            "## Rules",
            "- For the kept variant: keep that branch's body, delete the surrounding flag check and the other branches.",
            "- Boolean-style checks: keep the enabled path's body and drop the if-check (and any else branch).",
            "- If the kept branch renders nothing or does nothing, delete it entirely, including any component or helper that nothing else uses once the branch is gone. Do not leave a no-op mounted.",
            "- Remove the now-dead code you create: orphaned branches, unused imports, unused helpers.",
            "- Code only. Do NOT change the flag in PostHog, and do NOT touch unrelated code.",
            "- If the correct path is genuinely ambiguous at a site, leave it unchanged and list it in the PR description for a human to review.",
            "",
            "## Output",
            f'Open a draft pull request titled "{title}". In the description, summarise what you removed and anything you left for manual review.',
            'Describe the outcome accurately: when the baseline is kept because the experiment lost or was inconclusive, say the change was rolled back. Do not describe the kept variant as having "won".',
            *assign_lines,
        ]
    )
    return CleanupPrompt(title=title, description=description)
