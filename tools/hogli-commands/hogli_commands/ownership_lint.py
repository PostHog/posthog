"""CI fails on a test or story file that a branch leaves with no team owner, because its failures reach nobody."""

from __future__ import annotations

import subprocess

import click
from hogli.manifest import REPO_ROOT
from owners_yaml import runner_for_path

from hogli_commands.change_detection import matches_globs
from hogli_commands.preflight_checks import STORY_FILES, Outcome, Scope

HINT = (
    "Name the owning team in the nearest owners.yaml. An @handle alone does not count. "
    "`hogli owners:who <path>` shows which file applies."
)


def _fails_in_ci(path: str) -> bool:
    # Storybook runs stories as visual regression tests, so a story fails in CI like a test does.
    # The match is by file name, so a story outside the main Storybook's roots needs a team as well.
    # `runner_for_path` leaves stories out because it feeds the per-runner test census.
    # The `repo_invariants` path filter in .depot/workflows/ci-backend.yml must match the same files,
    # or `repo-checks` does not run for a pull request that only adds one.
    return runner_for_path(path) is not None or matches_globs(path, STORY_FILES)


def _teamless_files(against: str, committed_only: bool) -> list[str]:
    # A linked worktree gets the main clone's `owners_yaml`. Imported here, an older copy skips only this check.
    from owners_yaml import newly_unowned

    return newly_unowned(REPO_ROOT, against, committed_only=committed_only, teams_only=True, include=_fails_in_ci)


def check_test_owners(scope: Scope) -> Outcome:
    files = _teamless_files(scope.merge_base, scope.committed_only)
    if not files:
        return "pass", "the branch leaves no test or story file without a team owner"
    more = f" and {len(files) - 1} more" if len(files) > 1 else ""
    return "fail", f"the branch leaves {files[0]!r}{more} with no team owner. {HINT}"


@click.command(name="lint:test-owners", help="Fail when the branch leaves a test or story file with no team owner.")
@click.option("--against", default="origin/master", show_default=True, help="Ref to compare with, at its merge base.")
@click.option("--committed", is_flag=True, help="Read HEAD and not the working tree.")
def cmd_lint_test_owners(against: str, committed: bool) -> None:
    try:
        files = _teamless_files(against, committed)
    except subprocess.CalledProcessError as error:
        reason = error.stderr.strip() or "no merge base"
        raise click.ClickException(f"could not compare with {against!r}: {reason}") from error
    if not files:
        return
    # The pull request author controls each path. The GitHub Actions runner reads a workflow command
    # from `::` at the start of a line and from `##[` anywhere in it, so a path must not put one there.
    for path in files:
        click.echo(f"no team owner: {path!r}".replace("##[", "## ["))
    click.echo(HINT)
    raise SystemExit(1)
