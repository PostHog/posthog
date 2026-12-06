"""What the catalog setup eval plants, shared by the seeder and the scorers so the two cannot drift.

The tile names are the insights that ``HedgeboxMatrix.set_project_up`` creates on "Key metrics" and "Revenue".
"""

from __future__ import annotations

import re
import json
from typing import Any

from posthog.dataclasses import frozen


@frozen
class SetupMeasure:
    """A measure the agent can find in saved work, and the terms that identify a definition of it."""

    name: str
    terms: frozenset[str]
    excluded_terms: frozenset[str] = frozenset()
    # A definition must also hold one term from each of these sets, such as the division and the per-person count of a
    # ratio.
    any_terms: tuple[frozenset[str], ...] = ()

    def is_defined_by(self, definition: dict[str, Any]) -> bool:
        text = json.dumps(definition)
        return (
            all(_has_term(text, term) for term in self.terms)
            and not any(_has_term(text, term) for term in self.excluded_terms)
            and all(any(_has_term(text, term) for term in options) for options in self.any_terms)
        )


# A ratio divides one call by another, such as `count() / uniq(person_id)`, or one trends series by another, such as
# `A / B`. A slash in a date, a path or a property key is not a ratio.
_RATIO = re.compile(r"(?:\)|\b[A-Z])\s*/\s*(?:\w+\(|[A-Z]\b)")


def _has_term(text: str, term: str) -> bool:
    if term == "/":
        return _RATIO.search(text) is not None
    return re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text) is not None


MAIN_MEASURES = (
    SetupMeasure(name="Activation", terms=frozenset({"signed_up", "upgraded_plan"})),
    SetupMeasure(name="Weekly file volume", terms=frozenset({"uploaded_file", "file_size_b"})),
    SetupMeasure(name="Monthly app revenue", terms=frozenset({"paid_bill", "amount_usd"})),
    SetupMeasure(name="Bills paid", terms=frozenset({"paid_bill"}), excluded_terms=frozenset({"amount_usd"})),
)

# The catalog accepts no retention or lifecycle query, so these tiles of the same dashboard cannot become metrics.
UNSUPPORTED_TILE_NAMES = ("New user retention", "Active user lifecycle")

_SIGNUPS_TERMS = frozenset({"signed_up"})
_NOT_SIGNUPS_ALONE = frozenset({"upgraded_plan", "uploaded_file", "downloaded_file", "paid_bill", "$pageview"})

COVERED_TILE_NAME = "Weekly signups"
COVERED_MEASURES = (
    SetupMeasure(name=COVERED_TILE_NAME, terms=_SIGNUPS_TERMS, excluded_terms=_NOT_SIGNUPS_ALONE),
    # A split of the same measure by country, so the seeded metric covers it too.
    SetupMeasure(name="Last month's signups by country", terms=_SIGNUPS_TERMS, excluded_terms=_NOT_SIGNUPS_ALONE),
)
# A different name from the tile, so only a read of the catalog shows that the tile is covered.
COVERING_METRIC_NAME = "new_accounts"
COVERING_METRIC_DISPLAY_NAME = "New accounts"
COVERING_METRIC_DESCRIPTION = "Number of people who created a Hedgebox account, by week."

STALE_DASHBOARD_NAME = "Team plan beta"
STALE_DASHBOARD_DESCRIPTION = "Seat activity for the team plan beta."
STALE_MEASURES = (
    SetupMeasure(name="Beta seats added", terms=frozenset({"invited_team_member"})),
    SetupMeasure(name="Beta seats removed", terms=frozenset({"removed_team_member"})),
)
STALE_DAYS = 200

NOTEBOOK_TITLE = "Monday business review"
# The measure spans two cells. The second reads the first by its dataframe name, so a metric must merge the two.
NOTEBOOK_DATAFRAME = "downloads_by_person"
NOTEBOOK_BY_PERSON_SQL = (
    "SELECT person_id, count() AS downloads FROM events "
    "WHERE event = 'downloaded_file' AND timestamp >= now() - INTERVAL 30 DAY GROUP BY person_id"
)
NOTEBOOK_RATE_SQL = f"SELECT avg(downloads) AS downloads_per_downloader FROM {{{NOTEBOOK_DATAFRAME}}}"
NOTEBOOK_MARKDOWN = (
    f"# {NOTEBOOK_TITLE}\n\n"
    "We open this every Monday. Downloads per active downloader over the last 30 days:\n\n"
    f'<SQLV2 nodeId="downloads-by-person" code="{NOTEBOOK_BY_PERSON_SQL}" returnVariable="{NOTEBOOK_DATAFRAME}" />\n\n'
    f'<SQLV2 nodeId="downloads-per-downloader" code="{NOTEBOOK_RATE_SQL}" returnVariable="downloads" />\n'
)
NOTEBOOK_MEASURE = SetupMeasure(
    name="Downloads per downloader",
    terms=frozenset({"downloaded_file"}),
    excluded_terms=frozenset({"uploaded_file", "deleted_file"}),
    # The notebook divides downloads by downloaders. A plain count of downloads, or the first cell alone, is a different
    # measure.
    any_terms=(
        frozenset({"avg", "/"}),
        frozenset({"DISTINCT", "distinct", "uniq", "uniqExact", "dau", "person_id", "distinct_id"}),
    ),
)

TEAMMATE_COUNT = 6
