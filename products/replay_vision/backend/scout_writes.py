"""Rules a Signals scout's scanner writes must clear, on top of the scopes its token carries.

A person grants one scout `replay_scanner:write` from the scout's settings, and that grant is
deliberately narrower than the scope object: it excludes deletion, and it holds a scout to a credit
limit on any scanner it puts to work. Neither can be expressed in the token, because one scope
object covers the whole scanner surface, so both are enforced here.

Every rule applies to scout sandbox callers alone (`is_scout_sandbox_request`), so a person working
in the app or a personal API key sees no change.
"""

from collections.abc import Mapping
from typing import Any

from rest_framework.exceptions import PermissionDenied, ValidationError

from products.replay_vision.backend.core.scanners.stored_config import parse_experiment_config
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerType

DELETE_REFUSED = "Scouts cannot delete scanners. Set `enabled: false` to stop this one."

CREDIT_LIMIT_REQUIRED = (
    "Set a credit limit on a scanner you create. A scanner spends credits on every session it "
    "observes, so without one it can use up the organization's whole Replay vision budget. "
    "`vision-scanners-estimate` projects what a scanner will spend per month."
)

FREE_ONLY_NOT_CLEARABLE = (
    "Scouts cannot turn off free credits only on a scanner without its own credit limit. Set a credit limit "
    "first, or set `enabled: false` to stop the scanner."
)
CREDIT_LIMIT_NOT_CLEARABLE = (
    "Scouts cannot remove a scanner's credit limit. Raise the limit instead, or set "
    "`enabled: false` to stop the scanner."
)

CREDIT_LIMIT_REQUIRED_TO_ENABLE = (
    "Set a credit limit before you enable this scanner. It has none, and an enabled scanner with "
    "no limit can use up the organization's whole Replay vision budget."
)


def refuse_scout_scanner_scan(is_scout_caller: bool) -> None:
    if is_scout_caller:
        raise PermissionDenied("Scouts cannot start manual scans. Create or enable a scanner with a credit limit.")


def refuse_scout_scanner_delete(is_scout_caller: bool) -> None:
    """Refuse a scout's delete.

    Deleting a scanner is permanent and takes its past observations with it, so it fails the
    recoverable bar the other per-scout grants meet. Disabling covers the job the grant exists
    for: a scanner a scout stops keeps its history and a person can turn it back on.
    """
    if is_scout_caller:
        raise PermissionDenied(DELETE_REFUSED)


def _check_credit_ceiling(credit_limit: int, max_credit_limit: int | None) -> None:
    if max_credit_limit is None:
        raise ValidationError(
            {
                "credit_limit": "Set a finite organization Replay vision credit quota before a scout increases scanner spend."
            }
        )
    if credit_limit > max_credit_limit:
        raise ValidationError(
            {
                "credit_limit": "A scout's scanner credit limit cannot exceed the organization's Replay vision credit quota."
            }
        )


def _scope_settings(scope: "dict | None") -> "tuple | None":
    """A scope's settings as a comparable value, or None when it names no scope.

    Parsed rather than compared raw, so a resend that omits a defaulted key still reads as the
    scope it was read from.
    """
    # Deferred: the scope package imports the model this module is called from.
    from products.replay_vision.backend.scope.experiment import ExperimentScope  # noqa: PLC0415
    from products.replay_vision.backend.scope.registry import SETTINGS  # noqa: PLC0415

    if not isinstance(scope, dict) or scope.get("kind") != ExperimentScope.kind:
        return None
    settings_model = SETTINGS.get(scope["kind"])
    if settings_model is None:
        return None
    try:
        settings = settings_model(**{k: v for k, v in scope.items() if k != "kind"})
    except Exception:
        # An unparseable blob is not a value to compare; treat it as a change so the limit applies.
        return ("unparseable", repr(scope))
    return (scope["kind"], settings.model_dump())


def _has_launch_marker(store: Any) -> bool:
    return isinstance(store, dict) and store.get("start_on_launch") is True


def _legacy_store(instance: ReplayScanner, store: Any) -> Any:
    """The retired experiment type keeps its launch marker in `scanner_config`, no other type does."""
    return store if instance.scanner_type == ScannerType.EXPERIMENT else None


def _arms_start_on_launch(instance: ReplayScanner, attrs: Mapping[str, Any]) -> bool:
    """Whether this write newly arms a disabled scanner to start when its experiment launches.

    That is a deferred enable, so it takes the rule an enable takes. The marker sits in
    `scanner_config` on the retired experiment type and in `scope` under the scope flag, and
    `start_scanners_waiting_for_launch` honours either, so both have to reach the credit-limit rule.
    """
    arms_legacy = _has_launch_marker(_legacy_store(instance, attrs.get("scanner_config"))) and not _has_launch_marker(
        instance.scanner_config
    )
    arms_scope = _has_launch_marker(attrs.get("scope")) and not _has_launch_marker(instance.scope)
    return arms_legacy or arms_scope


def _waits_for_a_launch(instance: ReplayScanner, attrs: Mapping[str, Any]) -> bool:
    """Whether the scanner this write leaves behind is armed to start at launch, however it got there."""
    return _has_launch_marker(_legacy_store(instance, attrs.get("scanner_config", instance.scanner_config))) or (
        _has_launch_marker(attrs.get("scope", instance.scope))
    )


def _refuse_an_uncapped_scanner_that_starts_or_grows(*, turning_on: bool, changes_enabled_cost: bool) -> None:
    """A scanner with no cap of its own may be fixed or stopped, but not started or widened."""
    if turning_on:
        raise ValidationError({"credit_limit": CREDIT_LIMIT_REQUIRED_TO_ENABLE})
    if changes_enabled_cost:
        raise ValidationError(
            {
                "credit_limit": "Set a credit limit before you change the targeting, sampling, or model of an enabled scanner."
            }
        )


def check_scout_scanner_credit_limit(
    is_scout_caller: bool,
    *,
    instance: ReplayScanner | None,
    attrs: Mapping[str, Any],
    max_credit_limit: int | None = None,
) -> None:
    """Refuse a scout write that would leave a scanner able to scan with no cap on its spend.

    An enabled scanner sweeps matching recordings every few minutes and spends credits on each
    observation, and neither creating nor enabling one checks the organization's quota. A broad
    query can therefore exhaust a budget on the first sweeps. Wording in the run prompt is not a
    bound on that, so the rule is a required field: the scout sets the ceiling before the spend
    starts, and cannot take it away afterwards.

    A scout may fix the prompt or disable a scanner without a limit. Changes to targeting,
    sampling, or the model require a limit because they can increase its spend.
    """
    if not is_scout_caller:
        return
    if instance is None:
        if attrs.get("credit_limit") is None:
            raise ValidationError({"credit_limit": CREDIT_LIMIT_REQUIRED})
        _check_credit_ceiling(attrs["credit_limit"], max_credit_limit)
        return
    if "credit_limit" in attrs and attrs["credit_limit"] is None:
        raise ValidationError({"credit_limit": CREDIT_LIMIT_NOT_CLEARABLE})
    # Free-only is a spend ceiling too, so a scout cannot drop it unless the scanner keeps its own limit.
    if (
        instance.free_only
        and attrs.get("free_only") is False
        and attrs.get("credit_limit", instance.credit_limit) is None
    ):
        raise ValidationError({"free_only": FREE_ONLY_NOT_CLEARABLE})
    arms_start_on_launch = _arms_start_on_launch(instance, attrs)
    turning_on = (attrs.get("enabled") and not instance.enabled) or arms_start_on_launch
    cost_fields = {"query", "sampling_rate", "provider", "model", "experiment_targeting"}
    changes_cost = any(field in attrs and attrs[field] != getattr(instance, field) for field in cost_fields)
    if not changes_cost and instance.scanner_type == ScannerType.EXPERIMENT and "scanner_config" in attrs:
        # The experiment type keeps its scope (and therefore its volume) in scanner_config.
        changes_cost = (
            parse_experiment_config(attrs["scanner_config"]).experiment_scope() != instance.experiment_scope()
        )
    if not changes_cost and "scope" in attrs:
        # A scope decides which sessions the scanner sweeps, so widening or clearing one costs what
        # retargeting the legacy column costs. Compared through the parsed settings rather than the
        # raw blobs, because an editor resends the scope it read and a defaulted key it dropped
        # would otherwise read as a change.
        changes_cost = _scope_settings(attrs["scope"]) != _scope_settings(instance.scope)
    changes_enabled_cost = attrs.get("enabled", instance.enabled) and changes_cost
    credit_limit = attrs.get("credit_limit", instance.credit_limit)
    if credit_limit is None:
        _refuse_an_uncapped_scanner_that_starts_or_grows(
            turning_on=turning_on, changes_enabled_cost=changes_enabled_cost
        )
        return
    raises_limit = "credit_limit" in attrs and (instance.credit_limit is None or credit_limit > instance.credit_limit)
    # Without free-only, a running scanner bills up to its own limit, so that limit has to fit the org quota.
    # One armed to start on launch is about to run, so it counts as running here.
    armed_for_launch = _waits_for_a_launch(instance, attrs)
    starts_billing = (
        instance.free_only
        and attrs.get("free_only") is False
        and (attrs.get("enabled", instance.enabled) or armed_for_launch)
    )
    if turning_on or changes_enabled_cost or raises_limit or starts_billing:
        _check_credit_ceiling(credit_limit, max_credit_limit)
