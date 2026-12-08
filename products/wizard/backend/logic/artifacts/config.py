MAX_GIT_DIFF_BYTES = 30 * 1024 * 1024
MAX_GIT_DIFF_DOWNLOAD_BYTES = 2 * 1024 * 1024

PULL_REQUEST_TITLE = "Instrument application with PostHog"
PULL_REQUEST_BODY = "This pull request contains changes created by Wizard, PostHog's setup agent."
PULL_REQUEST_COMMIT_MESSAGE = "Set up PostHog"

RESULT_FILE_VERSION = 1
# The Wizard caps the result file at 64K characters. A character is at most 4 bytes in UTF-8.
MAX_RESULT_FILE_BYTES = 4 * 64 * 1024
MAX_RESULT_TITLE_LENGTH = 200
# Billed product keys are short; the value is echoed into logs when pricing refuses it.
MAX_RESULT_BILLING_TYPE_LENGTH = 100
