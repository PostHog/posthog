"""The contract every provider importer implements.

A provider importer knows one messaging tool: how to check and store its credentials, and how to page through each
kind of data it can import. It knows nothing about Temporal or run state. `runs.py` drives the steps, saves each page
together with the step's progress, and resumes a retried step from the last saved checkpoint.
"""

import json
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import field
from typing import Any, ClassVar, Literal

from posthog.dataclasses import frozen

from products.messaging.backend.provider_imports.images import TemplateImages
from products.workflows.backend.facade.contracts import EmailImageSource

# Where a step continues after a page. Each step defines its own keys. The values are JSON-safe because the
# checkpoint is stored in the run's `progress`.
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
    # What the step counts in its summary, as (key, label) pairs in display order.
    count_labels: tuple[tuple[str, str], ...] = ()
    # Steps that must complete first when the run includes them, such as opt-outs before contacts become people.
    requires: tuple[str, ...] = ()
    # Starts the steps in `requires` over in a new run. Continuing a failed run would skip whoever opted out since.
    requires_fresh: bool = False
    # Steps the run must include for this one to do anything, such as contacts for new people.
    needs: tuple[str, ...] = ()
    # Earlier steps that read the same records, so the number they read tells how long this one has left.
    total_from: tuple[str, ...] = ()
    # Creates or updates people, and each of those counts as an event on the bill.
    counts_as_events: bool = False
    # Added to the provider's `next_steps` while the step is shown.
    next_steps: tuple[str, ...] = ()
    # Left unselected until the person picks it, because it changes more than what PostHog stores about the import.
    opt_in: bool = False
    # A step this one does everything of. Selecting both runs only this one.
    replaces: str | None = None


@frozen
class DomainSetupCheck:
    """What the domain setup step would add, given the organization's limit on domains waiting for verification."""

    # In the order the step adds them. Domains another project in the organization already has don't use a slot.
    fits: tuple[str, ...]
    wont_fit: tuple[str, ...]
    unverified_slots_left: int
    unverified_limit: int
    # False when the check ran out of time before it read every domain, so `fits` and `wont_fit` may be short.
    checked_all: bool = True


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
    # None means the person has to choose.
    default: str | None = None


@frozen
class ImportCredentials:
    api_key: str = field(repr=False)
    # The stored integration the key came from, when the start reuses one instead of sending a key.
    stored_integration_id: int | None = None


@frozen
class ImportContext:
    team_id: int
    created_by_id: int | None
    integration_id: int | None
    # The key a provider with `retains_credentials = False` reads for this run only.
    api_key: str | None = field(default=None, repr=False)
    # Every step the run imports, for a step whose work depends on another step being selected.
    steps: tuple[str, ...] = ()
    # Names what the run stores, so a retried page overwrites what it stored before.
    run_id: str = ""
    settings: Mapping[str, str] = field(default_factory=dict)
    completed_steps: tuple[str, ...] = ()
    images: TemplateImages = field(default_factory=TemplateImages)
    # Category id by imported category key, from this team's earlier imports from the same tool, newest first.
    category_matches: Mapping[str, str] = field(default_factory=dict, repr=False)


ImportItemStatus = Literal["created", "skipped", "failed", "listed"]


@frozen
class ImportItem:
    """One object the step handled, such as a template, that the person running the import may need to act on."""

    label: str
    status: ImportItemStatus
    # A path in the app, for example the draft the step created.
    url: str | None = None
    notes: tuple[str, ...] = ()


@frozen
class PeopleImportPlan:
    """A list of contacts a page stored, which the run's workflow sends part by part once the step completes."""

    cohort_id: int
    storage_prefix: str
    chunks: int
    # False for a list whose people another list of the same page sends, so it only sets its cohort.
    send_events: bool
    # Set by the runner. The workflow checks this person can still edit persons before each write.
    created_by_id: int | None = None
    provider: str = ""
    step: str = ""


@frozen
class SavedPage:
    # How many records the page added or changed in PostHog. Records that already match do not count.
    imported: int
    # Problems with single records that do not fail the step.
    warnings: tuple[str, ...] = ()
    # Added to the step's totals. The summary shows only the keys in the step's `count_labels`.
    counts: Mapping[str, int] = field(default_factory=dict)
    items: tuple[ImportItem, ...] = ()
    people_imports: tuple[PeopleImportPlan, ...] = ()
    # Fails the step after the page's own writes commit, and leaves the step's progress as it was.
    error: str | None = None
    skipped: bool = False
    # Imported category key -> the existing category it was matched to. Saved on the step for later imports.
    category_matches: Mapping[str, str] = field(default_factory=dict)
    # The serialized size of the content the page stored. Set by a step that stores whole emails, so the runner can stop
    # it once its pages together store more than one import takes.
    stored_bytes: int | None = None


def stored_size(content: Mapping[str, Any]) -> int:
    return len(json.dumps(content, default=str).encode())


@frozen
class ImportPage:
    # How many source records the page read.
    processed: int
    # Writes the page to PostHog. The runner calls it in the transaction that saves the step's progress, so the page
    # and its counts and checkpoint commit together.
    save: Callable[[], SavedPage]
    # Where to continue when the step runs again after this page. None on the last page of the step.
    checkpoint: StepCheckpoint | None = None


class ImportProvider(ABC):
    key: ClassVar[str]
    label: ClassVar[str]
    # The steps in the order they run. Each one is safe to run again over records it already imported.
    steps: ClassVar[tuple[ImportStepSpec, ...]]
    # A provider whose key can do more than read keeps it only on the run, which clears it when it ends.
    retains_credentials: ClassVar[bool] = True
    # A new run continues each failed step of the run before it, when a step's checkpoint stays valid between runs.
    resumes_after_failure: ClassVar[bool] = False
    api_key_label: ClassVar[str] = "API key"
    api_key_help: ClassVar[str] = ""
    api_key_url: ClassVar[str | None] = None
    # What the import can't bring over, shown before it starts.
    not_imported: ClassVar[str] = ""
    # What the person does once the import has finished, in order.
    next_steps: ClassVar[tuple[str, ...]] = ()
    settings: ClassVar[tuple[ImportSettingSpec, ...]] = ()
    # Where the tool hosts images uploaded to it. None for a tool whose emails only show images hosted elsewhere.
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

    def check_domain_setup(
        self, team_id: int, organization_id: str, api_key: str | None, settings: Mapping[str, str]
    ) -> DomainSetupCheck:
        """Say which domains the domain setup step would add. Raises the ImportCredentials* errors like
        `check_credentials`, and ImportProviderUnavailable."""
        raise UnknownImportStep(f"{self.label} can't add sending domains.")

    @abstractmethod
    def run_step(self, step: str, context: ImportContext, checkpoint: StepCheckpoint | None) -> Iterator[ImportPage]:
        """Fetch one step's pages from `checkpoint`, or from the start when it is None, without saving them."""
