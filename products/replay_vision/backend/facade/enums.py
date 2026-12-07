"""Choice vocabularies that the replay vision models store and the API and settings name. No Django imports."""

from posthog.enums import LabeledStrEnum


class ScannerProvider(LabeledStrEnum):
    GOOGLE = "google", "Google"
