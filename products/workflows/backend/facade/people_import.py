"""Uploaded people lists: each row creates or updates a person, and the people form a static cohort."""

from products.workflows.backend.facade.contracts import (
    ContactChunkOutcome,
    ContactsCaptureFailed,
    ContactsCohortFilled,
    PeopleImportInvalid,
    ProviderContactsResult,
    StagedContact,
)
from products.workflows.backend.services.people_import import (
    MAX_PEOPLE_IMPORT_ROW_BYTES,
    MAX_PEOPLE_IMPORT_ROWS,
    start_people_import,
)
from products.workflows.backend.services.provider_cohorts import (
    MAX_SOURCE_NAME_LENGTH,
    described_static_cohorts,
    resend_segment_description,
)
from products.workflows.backend.services.provider_contacts import (
    discard_staged_contacts,
    fail_contacts_cohort,
    fill_contacts_cohort,
    import_contact_chunk,
    read_staged_contacts,
    send_provider_contact_properties,
    stage_provider_contacts,
    staged_contact_imports,
)

__all__ = [
    "MAX_PEOPLE_IMPORT_ROW_BYTES",
    "MAX_PEOPLE_IMPORT_ROWS",
    "ContactChunkOutcome",
    "ContactsCaptureFailed",
    "ContactsCohortFilled",
    "MAX_SOURCE_NAME_LENGTH",
    "PeopleImportInvalid",
    "ProviderContactsResult",
    "StagedContact",
    "described_static_cohorts",
    "discard_staged_contacts",
    "fail_contacts_cohort",
    "fill_contacts_cohort",
    "import_contact_chunk",
    "read_staged_contacts",
    "send_provider_contact_properties",
    "stage_provider_contacts",
    "resend_segment_description",
    "staged_contact_imports",
    "start_people_import",
]
