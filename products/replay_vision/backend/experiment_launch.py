from collections import defaultdict
from typing import Any

from django.db import transaction
from django.db.models import Q

from products.experiments.backend.facade.launch_signals import connect_experiment_launched
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerType

START_ON_LAUNCH_KEY = "start_on_launch"


def _waiting_for(experiment_id: int | None = None) -> Q:
    """Scanners saved off to wait for a launch, in either store that can hold the marker.

    The experiment type keeps its experiment and the marker in `scanner_config`; a scope keeps both
    in `scope`. A scanner is only armed when one store holds both, so a scope on an experiment-type
    row cannot arm the other store's experiment.
    """
    legacy = Q(scanner_type=ScannerType.EXPERIMENT, scanner_config__start_on_launch=True)
    scoped = Q(scope__kind="experiment", scope__start_on_launch=True)
    if experiment_id is not None:
        legacy &= Q(scanner_config__experiment_id=experiment_id)
        scoped &= Q(scope__experiment_id=experiment_id)
    return legacy | scoped


def start_scanners_waiting_for_launch(
    *, team_id: int, experiment_id: int, enabled_by: str = "experiment_launch", **kwargs: Any
) -> int:
    """Turn on the experiment's scanners saved off with `start_on_launch`, and return how many.

    Runs as the launch signal's receiver, and again from the reconciler for a launch whose receiver
    failed, so it is safe to run more than once.
    """
    # Deferred: pulls in access control, and this module loads in every process at startup.
    from products.replay_vision.backend.scanner_access import creator_can_scan  # noqa: PLC0415

    started: list[ReplayScanner] = []
    with transaction.atomic():
        waiting = (
            ReplayScanner.objects.select_related("created_by", "team__organization")
            .select_for_update(of=("self",))
            .filter(
                _waiting_for(experiment_id),
                team_id=team_id,
                enabled=False,
            )
        )
        for scanner in waiting:
            if not scanner.team.organization.is_ai_data_processing_approved or not creator_can_scan(scanner):
                # The sweep would turn it straight back off. It keeps waiting, so the reconciler's launch
                # catch-up starts it once consent returns, and turning it on by hand clears the marker.
                continue
            # Cleared with the enable, so a reset and relaunch never turns on a scanner its owner
            # turned off after the first launch. The marker sits in whichever store holds the
            # scanner's experiment.
            fields = ["enabled"]
            if (scanner.scanner_config or {}).get(START_ON_LAUNCH_KEY) is not None:
                scanner.scanner_config = {k: v for k, v in scanner.scanner_config.items() if k != START_ON_LAUNCH_KEY}
                fields.append("scanner_config")
            if isinstance(scanner.scope, dict) and scanner.scope.get(START_ON_LAUNCH_KEY) is not None:
                scanner.scope = {k: v for k, v in scanner.scope.items() if k != START_ON_LAUNCH_KEY}
                fields.append("scope")
            # nosemgrep: semgrep.rules.security.replay-vision-alert-state-direct-mutation — enables a ReplayScanner, not an alert; scanners have no state machine.
            scanner.enabled = True
            scanner.save(update_fields=fields)
            started.append(scanner)
    if not started:
        return 0
    # Deferred: both are heavy, and this module loads in every process at startup.
    from posthog.event_usage import report_user_action  # noqa: PLC0415

    from products.replay_vision.backend.scanner_lifecycle import scanner_lifecycle_properties  # noqa: PLC0415

    for scanner in started:
        if scanner.created_by is None:
            continue
        report_user_action(
            scanner.created_by,
            "replay_vision_scanner_enabled",
            {**scanner_lifecycle_properties(scanner), "enabled_by": enabled_by},
            team=scanner.team,
        )
    return len(started)


def start_scanners_of_launched_experiments() -> int:
    """Start the waiting scanners of every experiment that has launched, and return how many.

    The launch signal starts them, but its receiver is best-effort so it can never fail a launch.
    The launch has committed by then, so nothing else would retry a failed start.
    """
    # Deferred: the experiments replay facade pulls in the recordings query modules, which circle
    # back into this package's importers.
    from products.experiments.backend.facade.replay import launched_experiment_ids  # noqa: PLC0415

    waiting = (
        ReplayScanner.objects.filter(_waiting_for(), enabled=False)
        .values_list("team_id", "scanner_config__experiment_id", "scope__experiment_id")
        .distinct()
    )
    experiment_ids_by_team: dict[int, set[int]] = defaultdict(set)
    for team_id, config_experiment_id, scope_experiment_id in waiting:
        for experiment_id in (config_experiment_id, scope_experiment_id):
            if isinstance(experiment_id, int):
                experiment_ids_by_team[team_id].add(experiment_id)
    started = 0
    for team_id, experiment_ids in experiment_ids_by_team.items():
        for experiment_id in launched_experiment_ids(team_id, experiment_ids):
            started += start_scanners_waiting_for_launch(
                team_id=team_id, experiment_id=experiment_id, enabled_by="experiment_launch_retry"
            )
    return started


connect_experiment_launched(
    start_scanners_waiting_for_launch, dispatch_uid="replay_vision.start_scanners_waiting_for_launch"
)
