"""Kept separate from ``facade/api.py`` because ``CustomerAnalyticsConfig.ready`` imports it
during ``django.setup()``, so it must stay import-light."""

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

from posthog.dataclasses import frozen

if TYPE_CHECKING:
    from posthog.models.team import Team


@frozen
class AccountTargeting:
    """What a feature flag release condition can target on a team's accounts."""

    account_group_type_index: int | None
    # Canonical (lowercase, hyphenated) UUID strings, the form the flags service matches on.
    account_definition_ids: frozenset[str]


AccountTargetingProvider = Callable[["Team", Iterable[str]], AccountTargeting]

# customer_analytics owns the account data but already depends on this product, so it registers
# the read during django.setup() instead of this product importing it.
_provider: AccountTargetingProvider | None = None


def register_account_targeting_provider(provider: AccountTargetingProvider) -> None:
    global _provider
    _provider = provider


def get_account_targeting(team: "Team", definition_ids: Iterable[str]) -> AccountTargeting:
    if _provider is None:
        raise RuntimeError("No account targeting provider is registered. CustomerAnalyticsConfig.ready registers it.")
    return _provider(team, definition_ids)
