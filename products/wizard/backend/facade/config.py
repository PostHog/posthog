from datetime import timedelta

DEFAULT_WIZARD_VERSION = "2.86.0"
LATEST_WIZARD_VERSION = "latest"
WIZARD_REGISTRY_VERSION = 1
WIZARD_RUN_DEADLINE = timedelta(minutes=85)
WIZARD_ERROR_CODE_MAX_LENGTH = 50
WIZARD_ERROR_CODE_PATTERN = r"PHW_[A-Z][A-Z0-9_]*"
# The Wizard's record for a run that found no project it can work in. The run made no change and did not fail.
WIZARD_NOTHING_TO_SET_UP_CODE = "PHW_DETECT_NOTHING_TO_SET_UP"
WIZARD_GIT_DIFF_CONTENT_TYPE = "text/x-diff; charset=utf-8"
WIZARD_PULL_REQUEST_BRANCH_PREFIX = "posthog/wizard-"
WIZARD_REASON_MAX_LENGTH = 50
WIZARD_REASON_PATTERN = r"[a-z0-9]+(?:-[a-z0-9]+)*"
