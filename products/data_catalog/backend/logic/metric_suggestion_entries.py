"""Group the proposed metrics list by name, so that the list shows each metric name once.

A run can draft several definitions for one measure under one name. Each definition stays a variant of the entry,
so that a person can compare the definitions and save the right one.
"""

from collections.abc import Callable, Iterable

from ..facade.contracts import ListedSuggestion, ListedSuggestionEntry
from .metric_suggestions import metric_suggestions_for_reader
from .usage_proposed_metrics import ProposalRank, proposal_rank
from .usage_snapshots import UsageReader
from .usage_uncovered import camel_case_name


def _name_key(name: str) -> str:
    # Rows from runs before drafted names became camelCase keep their old spelling, such as user_signups.
    return camel_case_name(name).casefold()


def _usage_rank(suggestion: ListedSuggestion) -> tuple[int, ProposalRank]:
    return -suggestion.proposal.people, proposal_rank(suggestion.proposal)


def entries_by_name(suggestions: Iterable[ListedSuggestion]) -> list[ListedSuggestionEntry]:
    """One entry per name, at the list position of its best variant. Inside an entry, the most used variant is first."""
    variants: dict[str, list[ListedSuggestion]] = {}
    for suggestion in sorted(suggestions, key=lambda suggestion: proposal_rank(suggestion.proposal)):
        variants.setdefault(_name_key(suggestion.proposal.name), []).append(suggestion)
    entries = [sorted(named, key=_usage_rank) for named in variants.values()]
    return [ListedSuggestionEntry(name=named[0].proposal.name, variants=named) for named in entries]


def metric_suggestion_entries_for_reader(
    team_id: int, reader: Callable[[], UsageReader]
) -> list[ListedSuggestionEntry]:
    return entries_by_name(metric_suggestions_for_reader(team_id, reader))
