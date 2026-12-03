"""Background imports of opt-outs, suppressions, categories and templates from other messaging tools.

Each run executes in Temporal, so a long provider list does not hit the request timeout. The synchronous
Customer.io import in `customerio.py` stays available next to it.
"""

from collections.abc import Callable, Mapping
from dataclasses import field
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from posthog.dataclasses import frozen
from posthog.ph_client import feature_enabled_or_false

from products.messaging.backend.models.provider_import_run import (
    ImportProviderKey,
    ImportStepStatus,
    ProviderImportRun,
    ProviderImportStatus,
)
from products.messaging.backend.provider_imports import runs
from products.messaging.backend.provider_imports.base import (
    ImportCredentialsConflict,
    ImportCredentialsInvalid,
    ImportCredentialsMissing,
    ImportProvider,
    ImportProviderUnavailable,
    ImportStepSpec,
    UnknownImportStep,
)
from products.messaging.backend.provider_imports.contacts import NEW_PEOPLE_STEP
from products.messaging.backend.provider_imports.domain_setup import DOMAIN_SETUP_STEP as DOMAIN_SETUP_STEP
from products.messaging.backend.provider_imports.registry import PROVIDERS, UnknownImportProvider, get_provider

IMPORT_PROVIDER_CHOICES: list[tuple[str, str]] = [(value, str(label)) for value, label in ImportProviderKey.choices]
PROVIDER_IMPORT_STATUS_CHOICES: list[tuple[str, str]] = [
    (value, str(label)) for value, label in ProviderImportStatus.choices
]
IMPORT_STEP_STATUS_CHOICES: list[tuple[str, str]] = [(value, str(label)) for value, label in ImportStepStatus.choices]

TEMPLATE_IMAGES_FLAG = "workflows-import-template-images"

# Steps that write people and cohorts, so starting one needs the rights the people upload needs.
CONTACT_STEPS = frozenset({"contacts", NEW_PEOPLE_STEP, "contact_properties"})


RejectionReason = Literal[
    "unknown_provider", "invalid_steps", "invalid_settings", "missing_credentials", "invalid_credentials"
]


class ProviderImportRejected(Exception):
    """The request can't start an import: unknown provider or step, or missing or invalid credentials."""

    def __init__(self, message: str, reason: RejectionReason) -> None:
        super().__init__(message)
        self.reason = reason


class ProviderImportConflict(Exception):
    """An import is already running, or a different API key is stored."""


class ProviderImportUnavailable(Exception):
    """The provider did not respond while checking the API key. Starting again later can work."""


@frozen
class ImportStepOption:
    key: str
    label: str
    description: str
    opt_in: bool = False
    needs: tuple[str, ...] = ()
    counts_as_events: bool = False


@frozen
class ImportSettingChoiceOption:
    value: str
    label: str


@frozen
class ImportSettingOption:
    key: str
    label: str
    help: str
    choices: tuple[ImportSettingChoiceOption, ...]
    default: str | None


@frozen
class ImportProviderOption:
    key: str
    label: str
    steps: tuple[ImportStepOption, ...]
    retains_credentials: bool
    # Copy about the key, not the key, but the secret field check reads the names.
    api_key_label: str = field(repr=False)
    api_key_help: str = field(repr=False)
    api_key_url: str | None = field(repr=False)
    not_imported: str
    next_steps: tuple[str, ...]
    settings: tuple[ImportSettingOption, ...] = ()


@frozen
class ImportStepCount:
    key: str
    label: str
    value: int


@frozen
class ImportStepItem:
    label: str
    status: str
    url: str | None
    notes: tuple[str, ...]


@frozen
class ImportStepProgress:
    key: str
    label: str
    status: str
    processed: int
    imported: int
    warnings: tuple[str, ...]
    last_error: str | None
    counts: tuple[ImportStepCount, ...] = ()
    items: tuple[ImportStepItem, ...] = ()
    # How many warnings and items didn't fit in the run's stored progress.
    warnings_omitted: int = 0
    items_omitted: int = 0
    total: int | None = None
    seconds_left: int | None = None
    skipped: bool = False


@frozen
class ProviderImportRunState:
    id: UUID
    provider: str
    status: str
    steps: tuple[ImportStepProgress, ...]
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    settings: Mapping[str, str] = field(default_factory=dict)


def list_import_providers(team_uuid: str, organization_id: str) -> list[ImportProviderOption]:
    """The providers this team can import from."""
    return [
        ImportProviderOption(
            key=provider.key,
            label=provider.label,
            steps=tuple(
                ImportStepOption(
                    key=spec.key,
                    label=spec.label,
                    description=spec.description,
                    needs=spec.needs,
                    counts_as_events=spec.counts_as_events,
                    opt_in=spec.opt_in,
                )
                for spec in provider.steps
                if _flag_enabled(spec.feature_flag, team_uuid, organization_id)
            ),
            retains_credentials=provider.retains_credentials,
            api_key_label=provider.api_key_label,
            api_key_help=provider.api_key_help,
            api_key_url=provider.api_key_url,
            not_imported=_not_imported(provider, team_uuid, organization_id),
            next_steps=_next_steps(provider, team_uuid, organization_id),
            settings=tuple(
                ImportSettingOption(
                    key=spec.key,
                    label=spec.label,
                    help=spec.help,
                    choices=tuple(ImportSettingChoiceOption(value=c.value, label=c.label) for c in spec.choices),
                    default=spec.default,
                )
                for spec in provider.settings
            ),
        )
        for provider in PROVIDERS.values()
        if _flag_enabled(provider.feature_flag, team_uuid, organization_id)
    ]


def _next_steps(provider: ImportProvider, team_uuid: str, organization_id: str) -> tuple[str, ...]:
    provider_steps = provider.next_steps
    if provider.hosted_images_next_step is not None and _flag_enabled(TEMPLATE_IMAGES_FLAG, team_uuid, organization_id):
        provider_steps = tuple(step for step in provider_steps if step != provider.hosted_images_next_step)
    return (
        *provider_steps,
        *(
            step
            for spec in provider.steps
            if _flag_enabled(spec.feature_flag, team_uuid, organization_id)
            for step in spec.next_steps
        ),
    )


def _not_imported(provider: ImportProvider, team_uuid: str, organization_id: str) -> str:
    hidden_notes = (
        spec.hidden_note
        for spec in provider.steps
        if spec.hidden_note and not _flag_enabled(spec.feature_flag, team_uuid, organization_id)
    )
    return " ".join(filter(None, (provider.not_imported, *hidden_notes)))


def _flag_enabled(feature_flag: str | None, team_uuid: str, organization_id: str) -> bool:
    if feature_flag is None:
        return True
    return feature_enabled_or_false(
        feature_flag,
        team_uuid,
        groups={"organization": organization_id},
        group_properties={"organization": {"id": organization_id}},
        send_feature_flag_events=False,
    )


def template_image_access(
    team_uuid: str, organization_id: str, *, can_upload: Callable[[], bool]
) -> runs.ImageAccess | None:
    """Whether an import copies the images its emails show. None while that is off for the team."""
    if not _flag_enabled(TEMPLATE_IMAGES_FLAG, team_uuid, organization_id):
        return None
    return runs.COPY_IMAGES if can_upload() else runs.NO_IMAGE_ACCESS


def start_provider_import(
    team_id: int,
    provider: str,
    steps: list[str],
    api_key: str | None,
    created_by_id: int | None,
    settings: Mapping[str, str] | None = None,
    image_access: runs.ImageAccess | None = None,
) -> ProviderImportRunState:
    """Check the credentials and start a background import of the selected steps.

    `image_access` comes from `template_image_access`.

    Raises ProviderImportRejected for a request that can't work as sent, ProviderImportConflict when an import is
    already running or a different key is stored, and ProviderImportUnavailable when the provider can't check the
    key.
    """
    try:
        run = runs.start_run(team_id, provider, steps, api_key, created_by_id, settings, image_access)
    except (
        UnknownImportProvider,
        runs.InvalidImportSteps,
        runs.InvalidImportSettings,
        ImportCredentialsMissing,
        ImportCredentialsInvalid,
    ) as e:
        raise ProviderImportRejected(_rejection_message(e), _rejection_reason(e)) from e
    except (runs.ProviderImportAlreadyRunning, ImportCredentialsConflict) as e:
        raise ProviderImportConflict(str(e)) from e
    except ImportProviderUnavailable as e:
        raise ProviderImportUnavailable(f"{e} Try again in a few minutes.") from e
    return _to_state(run)


@frozen
class DomainSetupCheckResult:
    fits: tuple[str, ...]
    wont_fit: tuple[str, ...]
    unverified_slots_left: int
    unverified_limit: int
    checked_all: bool


def check_domain_setup(
    team_id: int, organization_id: str, provider: str, api_key: str | None, settings: Mapping[str, str] | None = None
) -> DomainSetupCheckResult:
    """Say which domains an import's domain setup step would add before the organization's limit stops it.

    Raises ProviderImportRejected for an unknown provider or a missing or rejected key, and ProviderImportUnavailable
    when the provider can't answer.
    """
    try:
        import_provider = get_provider(provider)
        resolved_settings = runs.resolve_settings(import_provider, settings or {})
        check = import_provider.check_domain_setup(team_id, organization_id, api_key, resolved_settings)
    except (
        UnknownImportProvider,
        UnknownImportStep,
        runs.InvalidImportSettings,
        ImportCredentialsMissing,
        ImportCredentialsInvalid,
    ) as e:
        raise ProviderImportRejected(_rejection_message(e), _rejection_reason(e)) from e
    except ImportProviderUnavailable as e:
        raise ProviderImportUnavailable(f"{e} Try again in a few minutes.") from e
    return DomainSetupCheckResult(
        fits=check.fits,
        wont_fit=check.wont_fit,
        unverified_slots_left=check.unverified_slots_left,
        unverified_limit=check.unverified_limit,
        checked_all=check.checked_all,
    )


def list_provider_import_runs(team_id: int, limit: int = 20) -> list[ProviderImportRunState]:
    """The team's most recent imports, newest first, without each step's items. A run can hold hundreds of items per
    step, which makes the list too large for an MCP client to read. `get_provider_import_run` returns them."""
    return [_to_state(run, with_items=False) for run in runs.list_runs(team_id, limit)]


def get_provider_import_run(team_id: int, run_id: UUID) -> ProviderImportRunState | None:
    run = runs.get_run(team_id, run_id)
    return _to_state(run) if run else None


def _rejection_message(error: Exception) -> str:
    if isinstance(error, UnknownImportProvider):
        return f"Unknown import provider: {error}."
    return str(error)


def _rejection_reason(error: Exception) -> RejectionReason:
    if isinstance(error, UnknownImportProvider):
        return "unknown_provider"
    if isinstance(error, (runs.InvalidImportSteps, UnknownImportStep)):
        return "invalid_steps"
    if isinstance(error, runs.InvalidImportSettings):
        return "invalid_settings"
    if isinstance(error, ImportCredentialsMissing):
        return "missing_credentials"
    return "invalid_credentials"


def _to_state(run: ProviderImportRun, with_items: bool = True) -> ProviderImportRunState:
    # After a rollback a run can name a provider this deploy lacks; its steps then show only their keys.
    provider = PROVIDERS.get(run.provider)
    specs = {spec.key: spec for spec in provider.steps} if provider else {}
    return ProviderImportRunState(
        id=run.id,
        provider=run.provider,
        status=run.status,
        steps=tuple(
            _step_progress(step, specs.get(step), run.progress.get(step, {}), run.progress, with_items)
            for step in run.steps
        ),
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
        settings=run.settings,
    )


def _step_progress(
    key: str,
    spec: ImportStepSpec | None,
    progress: dict[str, Any],
    run_progress: Mapping[str, dict[str, Any]],
    with_items: bool = True,
) -> ImportStepProgress:
    counts = progress.get("counts", {})
    estimate = _estimate(spec, progress, run_progress)
    stored_items = progress.get("items", [])
    items = stored_items if with_items else []
    return ImportStepProgress(
        key=key,
        label=spec.label if spec else key,
        status=progress.get("status", ImportStepStatus.PENDING.value),
        processed=progress.get("processed", 0),
        imported=progress.get("imported", 0),
        warnings=tuple(progress.get("warnings", [])),
        last_error=progress.get("last_error"),
        counts=tuple(
            ImportStepCount(key=count_key, label=label, value=counts[count_key])
            for count_key, label in (spec.count_labels if spec else ())
            if counts.get(count_key)
        ),
        items=tuple(
            ImportStepItem(
                label=item["label"], status=item["status"], url=item.get("url"), notes=tuple(item.get("notes", []))
            )
            for item in items
        ),
        warnings_omitted=progress.get("warnings_omitted", 0),
        items_omitted=progress.get("items_omitted", 0) + len(stored_items) - len(items),
        total=estimate.total,
        seconds_left=estimate.seconds_left,
        skipped=progress.get("skipped", False),
    )


@frozen
class _Estimate:
    total: int | None = None
    seconds_left: int | None = None


def _estimate(
    spec: ImportStepSpec | None, progress: Mapping[str, Any], run_progress: Mapping[str, dict[str, Any]]
) -> _Estimate:
    if spec is None or progress.get("status") != ImportStepStatus.RUNNING.value or progress.get("continued"):
        return _Estimate()
    totals = [
        source["processed"]
        for step in spec.total_from
        if (source := run_progress.get(step, {})).get("status") == ImportStepStatus.COMPLETED.value
        and not source.get("continued")
    ]
    processed = progress.get("processed", 0)
    # Contacts added since the earlier step can take the count past it, and then the total says nothing.
    if not totals or processed >= max(totals):
        return _Estimate()
    total = max(totals)
    since = progress.get("reading_since") or {}
    started_at = parse_datetime(since["at"]) if isinstance(since.get("at"), str) else None
    read = processed - since.get("processed", processed)
    elapsed = (timezone.now() - started_at).total_seconds() if started_at else 0
    if read <= 0 or elapsed <= 0:
        return _Estimate(total=total)
    return _Estimate(total=total, seconds_left=round((total - processed) * elapsed / read))
