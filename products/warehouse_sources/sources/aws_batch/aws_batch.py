import re
import json
import datetime as dt
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any

import requests
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from botocore.session import Session
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from products.warehouse_sources.sources.aws_batch._config import AwsBatchSourceConfig
from products.warehouse_sources.sources.aws_batch.settings import (
    AWS_BATCH_ENDPOINTS,
    BATCH_API_VERSION,
    NON_RETRYABLE_ERRORS,
    PAGE_SIZE,
    UNMODELED_OPERATION_PATHS,
)
from products.warehouse_sources.sources.sdk import (
    BoundedRetry,
    ResumableSourceManager,
    SourceResponse,
    aws_redact_values,
    camel_to_snake,
    frozen,
    make_tracked_session,
    sign_aws_request,
)

_REGION = re.compile(r"(?:af|ap|ca|cn|eu|il|me|mx|sa|us)-(?:gov-)?[a-z]+-\d+")
# A name wildcard includes every status without seven separate status walks.
ALL_JOBS_FILTER = [{"name": "JOB_NAME", "values": ["*"]}]
ALL_JOBS_ENDPOINTS = ("jobs", "service_jobs", "consumable_resource_jobs")
# Fan-out tables page their operation once per parent ARN, sent in this request field.
PARENT_FIELDS = {
    "jobs": "jobQueue",
    "service_jobs": "jobQueue",
    "quota_shares": "jobQueue",
    "consumable_resource_jobs": "consumableResource",
}

TRANSPORT_RETRY = BoundedRetry(
    total=3,
    backoff_factor=1,
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset({"POST"}),
    raise_on_status=False,
)


@frozen
class AwsBatchResumeConfig:
    next_token: str | None = None
    queue_arns: list[str] | None = None
    queue_index: int = 0
    complete: bool = False
    child_prefixes: list[str] | None = None
    child_counts: list[int] | None = None
    parent_index: int = 0
    child_offset: int = 0


class AwsBatchError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"AWS Batch request failed: {code} - {message}")
        self.code = code
        self.message = message

    @property
    def access_denied(self) -> bool:
        return "AccessDenied" in self.code or (
            self.code == "ClientException" and "not authorized to perform" in self.message
        )


class AwsBatchThrottleError(AwsBatchError):
    pass


def error_for_response(response: requests.Response) -> AwsBatchError:
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    code = str(
        response.headers.get("x-amzn-ErrorType")
        or body.get("__type")
        or body.get("code")
        or f"HTTP {response.status_code}"
    )
    code = code.split(":")[0].split("#")[-1]
    message = str(body.get("message") or body.get("Message") or response.text)[:500]
    # The transport retries HTTP 429 and 5xx. Only body-level throttles need another retry policy.
    if response.status_code == 400 and code in {"ThrottlingException", "TooManyRequestsException", "Throttling"}:
        return AwsBatchThrottleError(code, message)
    return AwsBatchError(code, message)


class AwsBatchClient:
    def __init__(
        self, config: AwsBatchSourceConfig, credentials: Credentials, api_version: str = BATCH_API_VERSION
    ) -> None:
        if api_version != BATCH_API_VERSION:
            raise ValueError(f"Unsupported AWS Batch API version: {api_version}")
        if not _REGION.fullmatch(config.region):
            raise ValueError("Enter an AWS region, such as us-east-1.")
        suffix = "amazonaws.com.cn" if config.region.startswith("cn-") else "amazonaws.com"
        self.url = f"https://batch.{config.region}.{suffix}"
        # REST-JSON has no version header. The pinned service model selects its request paths.
        self.model = Session().get_service_model("batch", api_version=api_version)
        self.region = config.region
        self._credentials = credentials
        self.session = make_tracked_session(
            retry=TRANSPORT_RETRY,
            redact_values=aws_redact_values(credentials),
        )

    @retry(
        retry=retry_if_exception_type(AwsBatchThrottleError),
        stop=stop_after_attempt(4),
        wait=wait_exponential_jitter(initial=1, max=30),
        reraise=True,
    )
    def request(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        if operation in self.model.operation_names:
            url = self.url + self.model.operation_model(operation).http["requestUri"]
        else:
            url = self.url + UNMODELED_OPERATION_PATHS[operation]
        body = json.dumps(payload).encode("utf-8")
        request = AWSRequest(method="POST", url=url, data=body, headers={"Content-Type": "application/json"})
        sign_aws_request(request, self._credentials, "batch", self.region)
        response = self.session.post(url, data=body, headers=dict(request.headers), timeout=60)
        if response.status_code >= 400:
            raise error_for_response(response)
        parsed = response.json()
        if not isinstance(parsed, dict):
            raise ValueError("AWS Batch returned an invalid response.")
        return parsed

    def close(self) -> None:
        self.session.close()


def normalize_row(item: dict[str, Any], region: str) -> dict[str, Any]:
    row = {camel_to_snake(name): value for name, value in item.items()}
    row["region"] = region
    for column in ("created_at", "started_at", "stopped_at", "scheduled_at"):
        if column in row and isinstance(row[column], int | float) and not isinstance(row[column], bool):
            row[column] = dt.datetime.fromtimestamp(row[column] / 1000, tz=dt.UTC) if row[column] else None
    return row


def next_page_token(body: dict[str, Any], previous_token: str | None) -> str | None:
    token = body.get("nextToken") or None
    if token is not None and (not isinstance(token, str) or token == previous_token):
        raise ValueError("AWS Batch returned an invalid or repeated page token.")
    return token


def is_service_queue(queue: dict[str, Any]) -> bool:
    return bool(queue.get("serviceEnvironmentOrder"))


def has_scheduling_policy(queue: dict[str, Any]) -> bool:
    # A queue can have quota shares only through a quota-share scheduling policy.
    return bool(queue.get("schedulingPolicyArn"))


def discover_arns(
    client: AwsBatchClient,
    manager: ResumableSourceManager[AwsBatchResumeConfig],
    operation: str,
    result_key: str,
    arn_key: str,
    include: Callable[[dict[str, Any]], bool] = lambda item: True,
) -> list[str]:
    arns: list[str] = []
    token = None
    while True:
        payload: dict[str, Any] = {"maxResults": PAGE_SIZE}
        if token:
            payload["nextToken"] = token
        body = client.request(operation, payload)
        arns.extend(item[arn_key] for item in body.get(result_key, []) if include(item))
        token = next_page_token(body, token)
        manager.safe_point()
        if token is None:
            return list(dict.fromkeys(arns))


def discover_queues(
    client: AwsBatchClient,
    manager: ResumableSourceManager[AwsBatchResumeConfig],
    include: Callable[[dict[str, Any]], bool] = lambda queue: True,
) -> list[str]:
    return discover_arns(client, manager, "DescribeJobQueues", "jobQueues", "jobQueueArn", include)


def discover_parents(
    client: AwsBatchClient, endpoint: str, manager: ResumableSourceManager[AwsBatchResumeConfig]
) -> list[str]:
    if endpoint == "consumable_resource_jobs":
        return discover_arns(client, manager, "ListConsumableResources", "consumableResources", "consumableResourceArn")
    if endpoint == "service_jobs":
        return discover_queues(client, manager, is_service_queue)
    if endpoint == "quota_shares":
        return discover_queues(client, manager, has_scheduling_policy)
    return discover_queues(client, manager)


def first_queue(client: AwsBatchClient, include: Callable[[dict[str, Any]], bool]) -> str | None:
    token = None
    while True:
        payload: dict[str, Any] = {"maxResults": PAGE_SIZE}
        if token:
            payload["nextToken"] = token
        body = client.request("DescribeJobQueues", payload)
        for queue in body.get("jobQueues", []):
            if include(queue):
                return queue["jobQueueArn"]
        token = next_page_token(body, token)
        if token is None:
            return None


def child_prefix(summary: dict[str, Any]) -> tuple[str, int] | None:
    job_id = summary["jobId"]
    # Child IDs are derived from the parent ID because ListJobs ignores the status filter for children.
    size = (summary.get("arrayProperties") or {}).get("size")
    if size and ":" not in job_id:
        return f"{job_id}:", size
    nodes = (summary.get("nodeProperties") or {}).get("numNodes")
    if nodes and "#" not in job_id:
        return f"{job_id}#", nodes
    return None


def get_child_rows(
    client: AwsBatchClient,
    region: str,
    manager: ResumableSourceManager[AwsBatchResumeConfig],
    state: AwsBatchResumeConfig,
) -> Iterator[list[dict[str, Any]]]:
    if state.queue_arns is None:
        state = replace(
            state, queue_arns=discover_queues(client, manager, include=lambda queue: not is_service_queue(queue))
        )
    queues = state.queue_arns or []
    while state.queue_index < len(queues):
        rows: list[dict[str, Any]] = []
        prefixes, counts = state.child_prefixes, state.child_counts or []
        if prefixes is None:
            payload: dict[str, Any] = {
                "maxResults": PAGE_SIZE,
                "jobQueue": queues[state.queue_index],
                "filters": ALL_JOBS_FILTER,
            }
            if state.next_token:
                payload["nextToken"] = state.next_token
            body = client.request("ListJobs", payload)
            token = next_page_token(body, state.next_token)
            parents = [parent for parent in map(child_prefix, body.get("jobSummaryList", [])) if parent]
            state = replace(
                state,
                next_token=token,
                child_prefixes=[prefix for prefix, _ in parents],
                child_counts=[count for _, count in parents],
                parent_index=0,
                child_offset=0,
            )
        elif state.parent_index >= len(prefixes):
            last_page = state.next_token is None
            state = replace(
                state,
                queue_index=state.queue_index + last_page,
                child_prefixes=None,
                child_counts=None,
            )
        else:
            prefix, count = prefixes[state.parent_index], counts[state.parent_index]
            end = min(state.child_offset + PAGE_SIZE, count)
            job_ids = [f"{prefix}{index}" for index in range(state.child_offset, end)]
            jobs = client.request("DescribeJobs", {"jobs": job_ids}).get("jobs", [])
            rows = [{**normalize_row(job, region), "parent_job_id": prefix[:-1]} for job in jobs]
            state = (
                replace(state, parent_index=state.parent_index + 1, child_offset=0)
                if end >= count
                else replace(state, child_offset=end)
            )
        manager.save_state(state)
        if rows:
            yield rows
        manager.safe_point()
    manager.save_state(replace(state, complete=True))
    manager.safe_point()


def snapshot_row(queue: str, body: dict[str, Any], region: str) -> dict[str, Any]:
    front = body.get("frontOfQueue") or {}
    updated = front.get("lastUpdatedAt")
    row = normalize_row({name: value for name, value in body.items() if name != "frontOfQueue"}, region)
    row["job_queue_arn"] = queue
    row["front_of_queue_jobs"] = front.get("jobs") or []
    row["last_updated_at"] = dt.datetime.fromtimestamp(updated / 1000, tz=dt.UTC) if updated else None
    return row


def get_snapshot_rows(
    client: AwsBatchClient,
    region: str,
    manager: ResumableSourceManager[AwsBatchResumeConfig],
    state: AwsBatchResumeConfig,
) -> Iterator[list[dict[str, Any]]]:
    if state.queue_arns is None:
        state = replace(state, queue_arns=discover_queues(client, manager))
    queues = state.queue_arns or []
    while state.queue_index < len(queues):
        queue = queues[state.queue_index]
        body = client.request("GetJobQueueSnapshot", {"jobQueue": queue})
        state = replace(state, queue_index=state.queue_index + 1)
        manager.save_state(state)
        yield [snapshot_row(queue, body, region)]
        manager.safe_point()
    manager.save_state(replace(state, complete=True))
    manager.safe_point()


def describe_page(
    client: AwsBatchClient,
    endpoint: str,
    items: list[dict[str, Any]],
    manager: ResumableSourceManager[AwsBatchResumeConfig] | None = None,
) -> list[dict[str, Any]]:
    if endpoint == "jobs":
        job_ids = [item["jobId"] for item in items]
        described: list[dict[str, Any]] = []
        for offset in range(0, len(job_ids), PAGE_SIZE):
            described.extend(
                client.request("DescribeJobs", {"jobs": job_ids[offset : offset + PAGE_SIZE]}).get("jobs", [])
            )
        return described
    if endpoint == "scheduling_policies":
        arns = [item["arn"] for item in items]
        if not arns:
            return []
        return client.request("DescribeSchedulingPolicies", {"arns": arns}).get("schedulingPolicies", [])
    if endpoint == "consumable_resources":
        described = []
        for item in items:
            described.append(
                client.request("DescribeConsumableResource", {"consumableResource": item["consumableResourceArn"]})
            )
            # The staged cursor still points at this page, so a hand-off here reads the page again.
            if manager is not None:
                manager.safe_point()
        return described
    return items


def get_rows(
    config: AwsBatchSourceConfig,
    credentials: Credentials,
    endpoint: str,
    manager: ResumableSourceManager[AwsBatchResumeConfig],
    api_version: str,
) -> Iterator[list[dict[str, Any]]]:
    endpoint_config = AWS_BATCH_ENDPOINTS[endpoint]
    state = manager.load_state() if manager.can_resume() else None
    state = state or AwsBatchResumeConfig()
    if state.complete:
        return
    client = AwsBatchClient(config, credentials, api_version)
    try:
        if endpoint == "job_children":
            yield from get_child_rows(client, config.region, manager, state)
            return
        if endpoint == "job_queue_snapshots":
            yield from get_snapshot_rows(client, config.region, manager, state)
            return
        parent_field = PARENT_FIELDS.get(endpoint)
        # queue_arns holds the parent ARNs of any fan-out table, not only job queues.
        if parent_field and state.queue_arns is None:
            state = replace(state, queue_arns=discover_parents(client, endpoint, manager))
        while not state.complete:
            payload: dict[str, Any] = {"maxResults": PAGE_SIZE}
            parent = None
            if parent_field:
                parents = state.queue_arns or []
                if state.queue_index >= len(parents):
                    manager.save_state(replace(state, complete=True))
                    manager.safe_point()
                    return
                parent = parents[state.queue_index]
                payload[parent_field] = parent
            if endpoint in ALL_JOBS_ENDPOINTS:
                payload["filters"] = ALL_JOBS_FILTER
            if state.next_token:
                payload["nextToken"] = state.next_token
            body = client.request(endpoint_config.operation, payload)
            items = body.get(endpoint_config.result_key, [])
            token = next_page_token(body, state.next_token)
            items = describe_page(client, endpoint, items, manager)
            if parent_field:
                queue_index = state.queue_index + (token is None)
                state = replace(state, next_token=token, queue_index=queue_index, complete=queue_index >= len(parents))
            else:
                state = replace(state, next_token=token, complete=token is None)
            rows = [normalize_row(item, config.region) for item in items]
            if endpoint == "service_jobs":
                rows = [{**row, "job_queue": parent} for row in rows]
            elif endpoint == "consumable_resource_jobs":
                rows = [{**row, "consumable_resource_arn": parent} for row in rows]
            manager.save_state(state)
            if rows:
                yield rows
            manager.safe_point()
    finally:
        client.close()


def credential_error_message(error: AwsBatchError) -> str:
    for pattern, message in NON_RETRYABLE_ERRORS.items():
        if pattern in str(error):
            return message
    return "Could not read AWS Batch data. Check the region and IAM permissions, then try again."


def validate_credentials(
    config: AwsBatchSourceConfig,
    credentials: Credentials,
    schema_name: str | None = None,
    api_version: str = BATCH_API_VERSION,
) -> tuple[bool, str | None]:
    if schema_name is not None and schema_name not in AWS_BATCH_ENDPOINTS:
        return False, f"Unknown AWS Batch table: {schema_name}"
    try:
        client = AwsBatchClient(config, credentials, api_version)
    except ValueError as error:
        return False, str(error)
    try:
        operation = AWS_BATCH_ENDPOINTS[schema_name].operation if schema_name else "DescribeJobQueues"
        if schema_name in ("jobs", "job_children"):
            if schema_name == "jobs":
                queues = client.request("DescribeJobQueues", {"maxResults": 1}).get("jobQueues", [])
                queue = queues[0]["jobQueueArn"] if queues else None
            else:
                queue = first_queue(client, lambda queue: not is_service_queue(queue))
            if queue:
                jobs = client.request(
                    "ListJobs",
                    {
                        "jobQueue": queue,
                        "maxResults": 1,
                        "filters": ALL_JOBS_FILTER,
                    },
                ).get("jobSummaryList", [])
                if jobs:
                    client.request("DescribeJobs", {"jobs": [jobs[0]["jobId"]]})
        elif schema_name == "service_jobs":
            queue = first_queue(client, is_service_queue)
            if queue:
                client.request(operation, {"jobQueue": queue, "maxResults": 1, "filters": ALL_JOBS_FILTER})
        elif schema_name == "job_queue_snapshots":
            queue = first_queue(client, lambda queue: True)
            if queue:
                client.request(operation, {"jobQueue": queue})
        elif schema_name == "quota_shares":
            queue = first_queue(client, has_scheduling_policy)
            if queue:
                client.request(operation, {"jobQueue": queue, "maxResults": 1})
        elif schema_name == "consumable_resource_jobs":
            resources = client.request("ListConsumableResources", {"maxResults": 1}).get("consumableResources", [])
            if resources:
                client.request(
                    operation,
                    {
                        "consumableResource": resources[0]["consumableResourceArn"],
                        "maxResults": 1,
                        "filters": ALL_JOBS_FILTER,
                    },
                )
        elif schema_name in ("scheduling_policies", "consumable_resources"):
            items = client.request(operation, {"maxResults": 1}).get(AWS_BATCH_ENDPOINTS[schema_name].result_key, [])
            describe_page(client, schema_name, items[:1])
        else:
            client.request(operation, {"maxResults": 1})
    except AwsBatchError as error:
        if schema_name is None and error.access_denied:
            return True, None
        return False, credential_error_message(error)
    except requests.RequestException:
        return False, "Could not reach AWS Batch. Check the region and try again."
    finally:
        client.close()
    return True, None


def aws_batch_source(
    config: AwsBatchSourceConfig,
    credentials: Credentials,
    endpoint: str,
    manager: ResumableSourceManager[AwsBatchResumeConfig],
    api_version: str = BATCH_API_VERSION,
) -> SourceResponse:
    endpoint_config = AWS_BATCH_ENDPOINTS.get(endpoint)
    if endpoint_config is None:
        raise ValueError(f"Unknown AWS Batch table: {endpoint}")
    return SourceResponse(
        name=endpoint,
        items=lambda: get_rows(config, credentials, endpoint, manager, api_version),
        primary_keys=list(endpoint_config.primary_keys),
        sort_mode=None,
        on_complete=manager.clear_state,
    )
