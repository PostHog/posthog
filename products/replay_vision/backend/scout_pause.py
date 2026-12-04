import structlog

from posthog.models import User
from posthog.permissions import get_authenticator_user_credential
from posthog.user_permissions import UserPermissions

from products.replay_vision.backend.models.replay_scanner import ReplayScanner
from products.replay_vision.backend.scout_source import SCOUT_SOURCE_PRODUCT
from products.signals.backend.facade import api as signals_facade
from products.signals.backend.facade.scout_access import has_canonical_team_access

logger = structlog.get_logger(__name__)


def pause_scanner_scouts(scanner: ReplayScanner, *, tag: str | None = None, acting_user: User | None = None) -> int:
    """Pause the scanner's scouts, optionally only those with `tag`, and return how many were paused.

    A scanner that no longer runs adds no observations, so its scouts would only re-read unchanged data
    on the customer's bill and alert on it. They are not turned back on with the scanner: the person
    resumes them, because the scanner cannot tell which scouts they had paused on purpose.

    Pass `acting_user` when a person stops the scanner, so a locked scout they may not pause keeps
    running. Leave it out for the sweep's own turn-offs.
    """
    paused = signals_facade.pause_scouts_for_source(
        scanner.team_id, SCOUT_SOURCE_PRODUCT, str(scanner.id), tag=tag, acting_user=acting_user
    )
    if paused:
        logger.info("replay_vision.scanner_scouts_paused", scanner_id=str(scanner.id), tag=tag, paused=paused)
    return paused


def pause_scouts_for_person(scanner: ReplayScanner, *, user: User, authenticator: object = None) -> int:
    """Pause the scouts of a scanner a person stopped, and return how many were paused.

    Scout configs live in the parent project, so a person whose membership or credential reaches only
    a child environment pauses nothing, which is the bar the scanner scouts API applies.
    `authenticator` is the request's, so a credential scoped to some teams is held to those teams.
    """
    credential = get_authenticator_user_credential(authenticator)
    scoped_team_ids = credential.scoped_teams if credential is not None else None
    if not has_canonical_team_access(scanner.team, UserPermissions(user=user), scoped_team_ids):
        return 0
    return pause_scanner_scouts(scanner, acting_user=user)
