"""The contract every provider importer implements.

A provider importer knows one messaging tool: how to check and store its credentials, and how to page through each
kind of data it can import. It knows nothing about Temporal or run state. `runs.py` drives the steps, saves each page
together with the step's progress, and resumes a retried step from the last saved checkpoint.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import field
from typing import ClassVar, Literal

from posthog.dataclasses import frozen

from products.messaging.backend.provider_imports.images import TemplateImages
from products.workflows.backend.facade.contracts import EmailImageSource

StepCheckpoint = dict[str, str | int]


class ImportStepError(Exception):
    """A failure whose message is safe to show the user. The run shows a generic message for any other exception."""


class ImportCredentialsMissing(ImportStepError):
    """The request has no API key and none is stored. The message names what is missing."""


class ImportCredentialsConflict(ImportStepError):
    """A key is stored and the request sends another one. The message tells the caller to delete it first."""


class ImportCredentialsInvalid(ImportStepError):
    """The provider rejected the API key. A retry does not fix this."""


class ImportTooLarge(ImportStepError):
    """The account holds more than one import takes. Another try reads the same data and stops at the same limit."""


class ImportAccessLost(ImportStepError):
    """The person who started the run can't make its changes anymore. Another try finds the same result."""


class ImportStepBlocked(ImportStepError):
    """A step the run needs first didn't complete, so this one doesn't run. Another try finds the same result."""


class ImportProviderUnavailable(ImportStepError):
    """The provider did not respond or returned a server error. A later retry can succeed."""


class UnknownImportStep(ImportStepError):
    """The provider has no step with this key."""


@frozen
class ImportStepSpec:
    key: str
    label: str
    description: str
    count_labels: tuple[tuple[str, str], ...] = ()
    requires: tuple[str, ...] = ()
    requires_fresh: bool = False
    needs: tuple[str, ...] = ()
    total_from: tuple[str, ...] = ()
    counts_as_events: bool = False
    feature_flag: str | None = None
    hidden_note: str = ""
    next_steps: tuple[str, ...] = ()


@frozen
class ImportSettingChoice:
    value: str
    label: str


@frozen
class ImportSettingSpec:
    """A choice the person makes before a run, beyond its steps and API key."""

    key: str
    label: str
    help: str
    choices: tuple[ImportSettingChoice, ...]
    default: str | None = None


@frozen
class ImportCredentials:
    api_key: str = field(repr=False)


@frozen
class ImportContext:
    team_id: int
    created_by_id: int | None
    integration_id: int | None
    api_key: str | None = field(default=None, repr=False)
    steps: tuple[str, ...] = ()
    run_id: str = ""
    settings: Mapping[str, str] = field(default_factory=dict)
    completed_steps: tuple[str, ...] = ()
    images: TemplateImages = field(default_factory=TemplateImages)


ImportItemStatus = Literal["created", "skipped", "failed", "listed"]


@frozen
class ImportItem:
    """One object the step handled, such as a template, that the person running the import may need to act on."""

    label: str
    status: ImportItemStatus
    url: str | None = None
    notes: tuple[str, ...] = ()


@frozen
class PeopleImportPlan:
    """A list of contacts a page stored, which the run's workflow sends part by part once the step completes."""

    cohort_id: int
    storage_prefix: str
    chunks: int
    send_events: bool
    created_by_id: int | None = None
    provider: str = ""
    step: str = ""


@frozen
class SavedPage:
    imported: int
    warnings: tuple[str, ...] = ()
    counts: Mapping[str, int] = field(default_factory=dict)
    items: tuple[ImportItem, ...] = ()
    people_imports: tuple[PeopleImportPlan, ...] = ()
    error: str | None = None
    skipped: bool = False


@frozen
class ImportPage:
    processed: int
    save: Callable[[], SavedPage]
    checkpoint: StepCheckpoint | None = None


class ImportProvider(ABC):
    key: ClassVar[str]
    label: ClassVar[str]
    steps: ClassVar[tuple[ImportStepSpec, ...]]
    retains_credentials: ClassVar[bool] = True
    resumes_after_failure: ClassVar[bool] = False
    feature_flag: ClassVar[str | None] = None
    api_key_label: ClassVar[str] = "API key"
    api_key_help: ClassVar[str] = ""
    api_key_url: ClassVar[str | None] = None
    not_imported: ClassVar[str] = ""
    next_steps: ClassVar[tuple[str, ...]] = ()
    hosted_images_next_step: ClassVar[str | None] = None
    settings: ClassVar[tuple[ImportSettingSpec, ...]] = ()
    image_source: ClassVar[EmailImageSource | None] = None

    @abstractmethod
    def check_credentials(
        self, team_id: int, api_key: str | None, settings: Mapping[str, str], steps: Sequence[str]
    ) -> ImportCredentials:
        """Choose the API key to import with and check it can read the selected `steps`. Without `api_key`, use the
        stored key.

        This runs before the import claims its run, so it must not store anything. Raises the ImportCredentials*
        errors, or ImportProviderUnavailable when the provider can't answer.
        """

    def check_step_access(self, team_id: int, credentials: ImportCredentials, steps: list[str]) -> None:
        """Refuse a key that can't read the selected steps, before the import claims its run. Raises
        ImportCredentialsInvalid, with a message naming what is missing. A provider whose keys all read the same does
        nothing here."""
        return None

    def store_credentials(self, team_id: int, credentials: ImportCredentials, created_by_id: int | None) -> int | None:
        """Store checked credentials on first use and return the integration id.

        This runs in the transaction that claims the run, so a request that loses the claim stores nothing. It does
        not run for a provider with `retains_credentials = False`.
        """
        raise NotImplementedError(f"{self.key} keeps its credentials on the run.")

    @abstractmethod
    def run_step(self, step: str, context: ImportContext, checkpoint: StepCheckpoint | None) -> Iterator[ImportPage]:
        """Fetch one step's pages from `checkpoint`, or from the start when it is None, without saving them."""
