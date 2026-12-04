from typing import Any, ClassVar, Protocol, TypeVar
from uuid import UUID

from posthog.dataclasses import frozen

from products.error_tracking.backend.models import ErrorTrackingIssueTag


class TaggerConfig(Protocol):
    @property
    def source(self) -> ErrorTrackingIssueTag.Source: ...


_Config = TypeVar("_Config")

# The thresholds of every decision model rule. A rule's label applies at or above JEV_RULE_YES_AT.
JEV_RULE_YES_AT = 0.7
JEV_RULE_NO_AT = 0.3
# The most decision model rules a team may have. The Jev tagger asks one question per rule in one decision request.
MAX_JEV_RULES_PER_TEAM = 10
# The event properties that the Jev tagger builds its request state from. A Jev answer tells whether the state
# matched the question, so a member who may not read one of these properties must not see a tag that Jev answers.
JEV_STATE_PROPERTIES = frozenset({"$exception_list", "$exception_level", "$current_url", "$lib"})


@frozen
class JevTaggerConfig:
    source: ClassVar[ErrorTrackingIssueTag.Source] = ErrorTrackingIssueTag.Source.JEV

    instructions: str
    yes_at: float
    no_at: float

    def __post_init__(self) -> None:
        if not 0 <= self.no_at < self.yes_at <= 1:
            raise ValueError(f"expected 0 <= no_at < yes_at <= 1, got no_at={self.no_at} yes_at={self.yes_at}")


@frozen
class RuleTaggerConfig:
    source: ClassVar[ErrorTrackingIssueTag.Source] = ErrorTrackingIssueTag.Source.RULE

    rule_id: UUID
    bytecode: list[Any]


@frozen
class IssueTagDefinition:
    key: str
    label: str
    # The tooltip a person sees. The Jev instructions are a separate text, written for a model.
    description: str
    question_version: int
    enabled_flag: str
    # The taggers that may answer this tag, highest rank first. Manual is not listed because it always ranks first.
    taggers: tuple[TaggerConfig, ...]
    color: str | None = None

    def sources_ranked_above(self, source: ErrorTrackingIssueTag.Source) -> tuple[ErrorTrackingIssueTag.Source, ...]:
        """The sources whose answers `source` cannot replace. A source this definition does not list ranks lowest."""
        sources_by_rank = (ErrorTrackingIssueTag.Source.MANUAL, *(tagger.source for tagger in self.taggers))
        if source not in sources_by_rank:
            raise ValueError(f"{source} does not answer the issue tag {self.key!r}")
        return sources_by_rank[: sources_by_rank.index(source)]

    def tagger_config(self, config_type: type[_Config]) -> _Config:
        for tagger in self.taggers:
            if isinstance(tagger, config_type):
                return tagger
        raise ValueError(f"the issue tag {self.key!r} has no {config_type.__name__}")


# The code tags. There are none, because a team gets only the tags of its own rules.
ISSUE_TAG_DEFINITIONS: tuple[IssueTagDefinition, ...] = ()
