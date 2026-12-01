# The OTel ``service.name`` the worker emits CI failure logs under, and the value the failure-logs
# read filters on. A mismatch between the two returns no logs for every PR, with no error. This
# module has no dependencies so that the read path does not import the OTel SDK.
CI_LOGS_SERVICE_NAME = "github-ci-logs"

# A pytest ``FAILED <nodeid>`` line, with the node id as group 1. Python's re and ClickHouse's re2
# read it the same way, so the log thinning and the ci_failures view agree on which lines are failures.
PYTEST_FAILED_TEST_PATTERN = r"FAILED (\S+::\S+)"
