# The OTel ``service.name`` the worker emits CI failure logs under, and the value the failure-logs
# read filters on. A mismatch between the two returns no logs for every PR, with no error. This
# module has no dependencies so that the read path does not import the OTel SDK.
CI_LOGS_SERVICE_NAME = "github-ci-logs"

# A pytest ``FAILED <nodeid>`` line, with the node id as group 1. The log thinning and the ci_failures
# view share it, so they agree on which lines are failures. ClickHouse's re2 reads ``\S`` as ASCII only,
# so Python must compile it with ``re.ASCII``.
PYTEST_FAILED_TEST_PATTERN = r"FAILED (\S+::\S+)"
