from __future__ import annotations

import re

import pytest

from check_pr_description import TEMPLATE_PATH, analyze, render_summary

TEMPLATE = TEMPLATE_PATH.read_text()
ONE_RELEASE_STATUS = re.sub(r"^- .*release-status: (behind-feature-flag|fully-available).*\n", "", TEMPLATE, flags=re.M)
FILLED = """## Problem

Reviewers cannot see which release a change ships in.

## Changes

- Adds the release name to the summary.

## How did you test this code?

- Ran the unit tests.

## Release status

- No feature flag controls this change <!-- release-status: no-feature-flag -->

## Docs update

- None.
"""


@pytest.mark.parametrize(
    "body,expected_missing,expected_summary",
    [
        pytest.param(
            ONE_RELEASE_STATUS, (), "keeps every template section and one release status", id="template-filled-in"
        ),
        pytest.param(
            FILLED, (), "keeps every template section and one release status", id="human-body-without-agent-context"
        ),
        pytest.param(TEMPLATE, (), "3 release statuses kept", id="all-release-bullets-left-in"),
        pytest.param(
            FILLED.replace("## Docs update", "<!--\n## Docs update\n-->").replace(
                "## How did you test this code?", "## Testing"
            ),
            ("How did you test this code?", "Docs update"),
            "2 template sections missing",
            id="renamed-and-commented-out-headings",
        ),
        pytest.param(
            FILLED.replace("## Docs update\n\n- None.\n", "```markdown\n## Docs update\n```\n"),
            ("Docs update",),
            "1 template section missing",
            id="heading-only-inside-a-fenced-example",
        ),
        pytest.param(
            FILLED + "\nThe flagged variant uses `release-status: behind-feature-flag`.\n",
            (),
            "2 release statuses kept",
            id="release-status-quoted-in-prose",
        ),
        pytest.param(
            FILLED.replace(" <!-- release-status: no-feature-flag -->", ""),
            (),
            "no release status",
            id="release-marker-dropped",
        ),
        pytest.param(
            FILLED.replace("no-feature-flag", "shipped"),
            (),
            "unknown release status",
            id="release-marker-not-in-template",
        ),
    ],
)
def test_pr_description_against_the_template(
    body: str, expected_missing: tuple[str, ...], expected_summary: str
) -> None:
    report = analyze(body, TEMPLATE)
    assert report.missing_headings == expected_missing
    assert render_summary(report) == expected_summary
