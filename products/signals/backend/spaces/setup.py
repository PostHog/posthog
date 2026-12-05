"""The first-space setup: a scout run that creates one working space for the person who asked."""

from __future__ import annotations

from posthog.models import Team, User

from products.signals.backend.models import SignalScoutRun
from products.signals.backend.spaces.contracts import FirstSpaceSetup, SetupStatus
from products.signals.backend.spaces.models import SignalSpace

FIRST_SPACE_SKILL_NAME = "signals-scout-first-space"

MAX_SETUP_GOALS = 3
MAX_SETUP_NEW_SCOUTS = 3
MAX_SETUP_REPORTS = 50


def start_first_space_setup(*, team: Team, user: User) -> SetupStatus:
    """Start the first-space scout for `user`. Raises `SetupRefused` when a gate refuses the run."""
    raise NotImplementedError


def first_space_setup_status(*, team: Team, user: User) -> SetupStatus:
    """Where the latest setup that `user` asked for stands."""
    raise NotImplementedError


def apply_first_space_setup(run: SignalScoutRun, setup: FirstSpaceSetup) -> SignalSpace:
    """Write everything the first-space scout decided, in one transaction, as the person who asked.

    Raises `SetupRefused` for a run of any other scout, and for a second call from the same run.
    """
    raise NotImplementedError
