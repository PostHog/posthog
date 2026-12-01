import json
from collections.abc import AsyncIterator, Generator, Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from requests import Response
from requests.exceptions import HTTPError

from products.warehouse_sources.sources.paymongo.settings import BASE_URL, ENDPOINTS, PAGE_SIZE, WEBHOOK_EVENTS
from products.warehouse_sources.sources.sdk import (
    Endpoint,
    EndpointResource,
    ExternalWebhookInfo,
    HttpBasicAuth,
    JSONResponseCursorPaginator,
    RESTAPIConfig,
    RESTClient,
    ResumableSourceManager,
    SourceInputs,
    SourceResponse,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSourceManager,
    flatten_jsonapi,
    frozen,
    make_tracked_session,
    rest_api_resource,
    rest_api_resources,
    schema_for_resource,
)

if TYPE_CHECKING:
    import pyarrow as pa

    from products.warehouse_sources.sources.sdk import HogFunctionTemplateDC


PROBE_PARAMS: dict[str, dict[str, int]] = {"single": {}, "ledger": {"per_page": 1}}
SINGLE_PAGE_LABELS = {"links": "payment links", "customers": "customers"}
# Diagnostic samples store response bodies, and the scrubber does not detect secrets or customer names here.
UNSAMPLED_SCHEMAS = frozenset({"webhooks", "customers"})


@frozen
class PaymongoResumeConfig:
    paginator_state: dict[str, Any] | None = None
    finished: bool = False


class PaymongoAuth(HttpBasicAuth):
    def secret_values(self) -> tuple[str, ...]:
        # PayMongo puts the secret in the username; the shared Basic auth redacts the password.
        return (self.username,) if self.username else ()


class PaymongoCursorPaginator(JSONResponseCursorPaginator):
    def __init__(self, cursor_param: str = "after") -> None:
        super().__init__(cursor_path="data[-1].id", cursor_param=cursor_param)

    def update_state(self, response: Response, data: list[Any] | None = None) -> None:
        previous = self._cursor_value
        super().update_state(response, data)
        if response.json().get("has_more") is False:
            self._has_next_page = False
        elif self.has_next_page and self._cursor_value == previous:
            raise ValueError("PayMongo repeated a pagination cursor. The sync cannot continue safely.")


class PaymongoLedgerPaginator(JSONResponseCursorPaginator):
    # Ledger lists return a bare array with no has_more flag, so a short page is the last one.
    def __init__(self) -> None:
        super().__init__(cursor_param="after")
        self._seen_cursors: set[str] = set()

    def set_resume_state(self, state: dict[str, Any]) -> None:
        super().set_resume_state(state)
        if self._cursor_value is not None:
            self._seen_cursors.add(self._cursor_value)

    def update_state(self, response: Response, data: list[Any] | None = None) -> None:
        rows = data or []
        if len(rows) < PAGE_SIZE:
            self._has_next_page = False
            return
        last = rows[-1]
        cursor = last.get("id") if isinstance(last, dict) else None
        if not isinstance(cursor, str) or not cursor:
            raise ValueError("PayMongo returned a ledger page whose last row has no id. The sync cannot continue.")
        if cursor in self._seen_cursors:
            raise ValueError("PayMongo repeated a pagination cursor. The sync cannot continue safely.")
        self._seen_cursors.add(cursor)
        self._cursor_value = cursor
        self._has_next_page = True


def normalize_row(item: dict[str, Any]) -> dict[str, Any]:
    row = flatten_jsonapi(item, relationships_as_ids=False)
    row.pop("secret_key", None)
    for field in ("created_at", "updated_at"):
        if isinstance(row.get(field), int | float):
            row[field] = datetime.fromtimestamp(row[field], tz=UTC)
    return row


def normalize_plan_row(item: dict[str, Any]) -> dict[str, Any]:
    # The plan's scheduled/on_demand type clashes with the JSON:API resource type at the row root.
    attributes = item.get("attributes")
    row = normalize_row(item)
    row["plan_type"] = attributes.get("type") if isinstance(attributes, dict) else None
    return row


def get_resource(name: str) -> EndpointResource:
    settings = schema_for_resource(ENDPOINTS, name)
    endpoint: Endpoint = {"path": settings.path, "data_selector": "data", "data_selector_required": True}
    if settings.pagination == "single":
        # These lists document no cursor; fail instead of silently importing a partial collection.
        endpoint["paginator"] = "single_page"
        endpoint["response_actions"] = [
            {
                "status_code": 200,
                "json_field": "has_more",
                "json_values": [True],
                "action": "raise",
                "message": f"PayMongo returned more {SINGLE_PAGE_LABELS.get(name, name)} than its list API can return.",
            }
        ]
    elif settings.pagination == "payout":
        endpoint["params"] = {"limit": PAGE_SIZE}
        endpoint["paginator"] = {
            "type": "cursor",
            "cursor_path": "pagination.next_cursor",
            "cursor_param": "after",
        }
    elif settings.pagination == "ledger":
        endpoint["data_selector"] = None
        endpoint["params"] = {"per_page": PAGE_SIZE}
        endpoint["paginator"] = PaymongoLedgerPaginator()
    else:
        endpoint["params"] = {"limit": PAGE_SIZE}
        endpoint["paginator"] = PaymongoCursorPaginator(cursor_param=settings.cursor_param)
    resource: EndpointResource = {
        "name": name,
        "endpoint": endpoint,
        "data_map": normalize_plan_row if name == "subscription_plans" else normalize_row,
        "primary_key": list(settings.primary_keys),
    }
    if name == "refunds":
        endpoint["params"] = {
            "payment_id": {"type": "resolve", "resource": "payments", "field": "id"},
            "data.attributes.limit": PAGE_SIZE,
        }
        endpoint["paginator"] = PaymongoCursorPaginator(cursor_param="data.attributes.after")
    elif name == "payout_transactions":
        endpoint["params"] = {
            "payout_id": {"type": "resolve", "resource": "payouts", "field": "id"},
            "limit": PAGE_SIZE,
        }
        resource["include_from_parent"] = ["id"]
    return resource


def pull_rows(
    api_key: str, inputs: SourceInputs, manager: ResumableSourceManager[PaymongoResumeConfig]
) -> Generator[list[dict[str, Any]]]:
    state = manager.load_state() if manager.can_resume() else None
    if state and state.finished:
        return

    def save_state(paginator_state: dict[str, Any] | None) -> None:
        manager.save_state(PaymongoResumeConfig(paginator_state=paginator_state, finished=paginator_state is None))

    settings = schema_for_resource(ENDPOINTS, inputs.schema_name)
    auth = PaymongoAuth(username=api_key, password="")
    with make_tracked_session(
        redact_values=auth.secret_values(), capture=inputs.schema_name not in UNSAMPLED_SCHEMAS
    ) as session:
        config: RESTAPIConfig = {
            "client": {"base_url": settings.base_url, "auth": auth, "session": session, "request_timeout": 30},
            "resources": [get_resource(inputs.schema_name)],
        }
        initial_state = state.paginator_state if state else None
        if settings.parent:
            config["resources"].insert(0, get_resource(settings.parent))
            resources = rest_api_resources(
                config,
                inputs.team_id,
                inputs.job_id,
                None,
                resume_hook=save_state,
                initial_paginator_state=initial_state,
            )
            resource = next(resource for resource in resources if resource.name == inputs.schema_name)
        else:
            resource = rest_api_resource(
                config,
                inputs.team_id,
                inputs.job_id,
                None,
                resume_hook=save_state,
                initial_paginator_state=initial_state,
            )
        yield from resource
    manager.save_state(PaymongoResumeConfig(finished=True))


def webhook_table(table: "pa.Table", client: "PaymongoClient") -> "pa.Table":
    from products.warehouse_sources.sources.sdk.internals import (  # noqa: PLC0415 - keeps Arrow off the source registration path
        table_from_py_list,
    )

    latest: dict[str, dict[str, Any]] = {}
    refunded: set[str] = set()
    for event in table.to_pylist():
        if isinstance(event["data"], str):
            event["data"] = json.loads(event["data"])
        attributes = event["data"]["attributes"]
        item = attributes["data"]
        is_refund = item["type"] == "refund"
        if is_refund:
            refund_attributes = item.get("attributes")
            payment_id = refund_attributes.get("payment_id") if isinstance(refund_attributes, dict) else None
        else:
            payment_id = item.get("id")
        created_at = attributes.get("created_at")
        if not payment_id or created_at is None:
            continue
        if is_refund:
            refunded.add(payment_id)
        previous = latest.get(payment_id)
        if previous is None or created_at >= previous["data"]["attributes"]["created_at"]:
            latest[payment_id] = event
    rows = []
    for payment_id, event in latest.items():
        # Refund events can contain only the refund, so retrieve the payment's current snapshot.
        item = (
            client.request("GET", f"payments/{quote(payment_id, safe='')}").json()["data"]
            if payment_id in refunded
            else event["data"]["attributes"]["data"]
        )
        rows.append(normalize_row(item))
    return table_from_py_list(rows)


def paymongo_source(
    api_key: str,
    inputs: SourceInputs,
    manager: ResumableSourceManager[PaymongoResumeConfig],
    webhook_manager: WebhookSourceManager,
) -> SourceResponse:
    settings = schema_for_resource(ENDPOINTS, inputs.schema_name)

    async def items() -> AsyncIterator[Any]:
        if inputs.schema_name == "payments" and await webhook_manager.webhook_enabled():
            async for table in webhook_manager.get_items(
                table_transformer=lambda table: webhook_table(table, PaymongoClient(api_key))
            ):
                yield table
        else:
            for page in pull_rows(api_key, inputs, manager):
                yield page

    return SourceResponse(
        name=inputs.schema_name,
        items=items,
        primary_keys=list(settings.primary_keys),
        partition_keys=[settings.partition_key],
        partition_mode="datetime",
        partition_format="month",
        sort_mode=None,
        supports_resume=settings.pagination != "single",
    )


class PaymongoClient:
    def __init__(self, api_key: str) -> None:
        self.auth = PaymongoAuth(username=api_key, password="")

    def request(self, method: str, path: str, base_url: str = BASE_URL, **kwargs: Any) -> Response:
        with make_tracked_session(redact_values=self.auth.secret_values(), capture=False) as session:
            response = session.request(method, base_url + path, auth=self.auth, timeout=30, **kwargs)
            response.raise_for_status()
            return response

    def validate_credentials(self, schema_name: str | None) -> tuple[bool, str | None]:
        name = schema_name or "payments"
        endpoint = schema_for_resource(ENDPOINTS, name)
        probe = ENDPOINTS[endpoint.parent] if endpoint.parent else endpoint
        try:
            response = self.request(
                "GET",
                probe.path,
                base_url=probe.base_url,
                params=PROBE_PARAMS.get(probe.pagination, {"limit": 1}),
            )
            parents = response.json()["data"] if endpoint.parent else []
            if name == "refunds" and parents:
                self.request(
                    "GET",
                    "refunds",
                    params={"data.attributes.payment_id": parents[0]["id"], "data.attributes.limit": 1},
                )
            elif name == "payout_transactions" and parents:
                self.request(
                    "GET",
                    endpoint.path.format(payout_id=quote(parents[0]["id"], safe="")),
                    params={"limit": 1},
                )
        except HTTPError as error:
            status = error.response.status_code if error.response is not None else None
            if status == 401:
                return (
                    False,
                    "PayMongo rejected your secret API key. Check the key in your PayMongo dashboard and reconnect.",
                )
            if status == 403:
                if schema_name is None:
                    return True, None
                return False, "Your PayMongo API key cannot access this table. Check your account permissions."
            raise
        return True, None

    def webhooks(self) -> Iterator[dict[str, Any]]:
        client = RESTClient(base_url=BASE_URL, auth=self.auth, capture=False, request_timeout=30)
        try:
            for page in client.paginate(
                "webhooks",
                params={"limit": PAGE_SIZE},
                paginator=PaymongoCursorPaginator(),
                data_selector="data",
                data_selector_required=True,
            ):
                yield from page
        finally:
            client.session.close()

    def create_webhook(self, webhook_url: str) -> WebhookCreationResult:
        existing = next((item for item in self.webhooks() if item["attributes"]["url"] == webhook_url), None)
        if existing:
            identifier = quote(existing["id"], safe="")
            self.request(
                "PUT", f"webhooks/{identifier}", json={"data": {"attributes": {"events": list(WEBHOOK_EVENTS)}}}
            )
            response = self.request("POST", f"webhooks/{identifier}/enable")
        else:
            response = self.request(
                "POST", "webhooks", json={"data": {"attributes": {"url": webhook_url, "events": list(WEBHOOK_EVENTS)}}}
            )
        secret = response.json()["data"]["attributes"].get("secret_key")
        return WebhookCreationResult(
            success=True,
            extra_inputs={"signing_secret": secret} if secret else {},
            pending_inputs=[] if secret else ["signing_secret"],
        )

    def delete_webhook(self, webhook_url: str) -> WebhookDeletionResult:
        for item in self.webhooks():
            if item["attributes"]["url"] == webhook_url:
                self.request("POST", f"webhooks/{quote(item['id'], safe='')}/disable")
        return WebhookDeletionResult(success=True)

    def get_external_webhook_info(self, webhook_url: str) -> ExternalWebhookInfo:
        for item in self.webhooks():
            attributes = item["attributes"]
            if attributes["url"] == webhook_url:
                return ExternalWebhookInfo(
                    exists=True, url=webhook_url, enabled_events=attributes["events"], status=attributes["status"]
                )
        return ExternalWebhookInfo(exists=False)


def webhook_template() -> "HogFunctionTemplateDC":
    from products.warehouse_sources.sources.sdk import (  # noqa: PLC0415 - keeps the template dependencies off the source registration path
        HogFunctionTemplateDC,
    )

    return HogFunctionTemplateDC(
        status="alpha",
        free=False,
        type="warehouse_source_webhook",
        id="template-warehouse-source-paymongo",
        name="PayMongo warehouse source webhook",
        description="Receive PayMongo payment updates for the data warehouse",
        icon_url="/static/services/paymongo.png",
        category=["Data warehouse"],
        code_language="hog",
        code="""
if (request.method != 'POST') {
    return {'httpResponse': {'status': 405, 'body': 'Method not allowed'}}
}
if (empty(inputs.signing_secret)) {
    return {'httpResponse': {'status': 200, 'body': 'Signing secret not configured, delivery dropped'}, 'appMetric': 'missing_credential'}
}
let header := request.headers['paymongo-signature']
if (empty(header)) {
    return {'httpResponse': {'status': 401, 'body': 'Missing signature'}}
}
let parts := {}
for (let part in splitByString(',', header)) {
    let pair := splitByString('=', trim(part))
    if (length(pair) == 2) { parts[pair[1]] := pair[2] }
}
let signature := request.body.data.attributes.livemode ? parts.li : parts.te
if (empty(parts.t) or empty(signature)) {
    return {'httpResponse': {'status': 401, 'body': 'Missing signature'}}
}
let expected := sha256HmacChain([inputs.signing_secret, concat(parts.t, '.', request.stringBody)], 'hex')
if (expected != signature) {
    return {'httpResponse': {'status': 401, 'body': 'Bad signature'}}
}
let age := toInt(toUnixTimestamp(now())) - toInt(parts.t)
if (age > 300 or age < -300) {
    return {'httpResponse': {'status': 401, 'body': 'Timestamp outside tolerance'}}
}
let attributes := request.body.data.attributes
if (not (attributes.data.type in ['payment', 'refund']) or not (attributes.type in ['payment.paid', 'payment.failed', 'payment.refunded', 'payment.refund.updated'])) {
    return {'httpResponse': {'status': 200, 'body': 'Event skipped'}}
}
let schemaId := inputs.schema_mapping?.['payment']
if (empty(schemaId)) { return {'httpResponse': {'status': 200, 'body': 'Table not selected'}} }
produceToWarehouseWebhooks(request.body, schemaId)
""",
        inputs_schema=[
            {"type": "string", "key": "signing_secret", "label": "Signing secret", "required": True, "secret": True},
            {
                "type": "json",
                "key": "schema_mapping",
                "label": "Schema mapping",
                "required": True,
                "hidden": True,
                "secret": False,
            },
            {
                "type": "string",
                "key": "source_id",
                "label": "Source ID",
                "required": True,
                "hidden": True,
                "secret": False,
            },
        ],
    )
