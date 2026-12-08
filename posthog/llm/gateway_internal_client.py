import dataclasses
from datetime import UTC, date, datetime
from typing import Any

from django.conf import settings

import httpx

INTERNAL_API_TIMEOUT_SECONDS = 5.0
REPORTED_SPEND_TIMEOUT_SECONDS = 2.0
USAGE_REPORT_TIMEOUT_SECONDS = 35.0
IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
INTERNAL_ACTOR_HEADER = "X-Internal-Actor"
# Ledger provenance tag (meta.source): admin-originated vs the billing path's
# "billing". The acting human is audited in ActivityLog, not here.
ADMIN_ACTOR = "posthog-admin"
TASKS_COMPUTE_ACTOR = "tasks-compute"


class AIGatewayInternalError(Exception):
    """An ai-gateway internal admin API call failed."""


class AIGatewayNotConfigured(AIGatewayInternalError):
    """AI_GATEWAY_INTERNAL_URL / AI_GATEWAY_INTERNAL_TOKEN are not set."""


@dataclasses.dataclass(frozen=True)
class LedgerEntry:
    when: str
    kind: str
    source: str
    destination: str
    amount: str
    reference: str


@dataclasses.dataclass(frozen=True)
class Wallet:
    team_id: int
    # known=False is a real team with no gateway account yet; has_ledger=False
    # is a deploy without the ledger backend wired (e.g. dev) — balance is None
    # in both cases.
    known: bool
    has_ledger: bool
    balance: str | None
    recent: list[LedgerEntry]


@dataclasses.dataclass(frozen=True)
class CreditResult:
    team_id: int
    entry_id: str
    amount_usd: str
    balance_usd: str
    duplicate: bool


@dataclasses.dataclass(frozen=True)
class ReportedSpendResponse:
    status_code: int
    body: dict[str, Any] | None
    text: str


def _config() -> tuple[str, str]:
    url = (settings.AI_GATEWAY_INTERNAL_URL or "").rstrip("/")
    token = settings.AI_GATEWAY_INTERNAL_TOKEN or ""
    if not url or not token:
        raise AIGatewayNotConfigured("AI_GATEWAY_INTERNAL_URL and AI_GATEWAY_INTERNAL_TOKEN must be set")
    return url, token


def _auth_headers(token: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if extra:
        headers.update(extra)
    return headers


def get_wallet(team_id: int) -> Wallet:
    url, token = _config()
    try:
        # trust_env=False keeps the in-cluster call off the egress proxy.
        response = httpx.get(
            f"{url}/internal/admin/api/teams/{team_id}",
            headers=_auth_headers(token),
            timeout=INTERNAL_API_TIMEOUT_SECONDS,
            trust_env=False,
        )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise AIGatewayInternalError(f"wallet read failed: {exc}") from exc

    wallet = data.get("wallet") or {}
    recent = [
        LedgerEntry(
            when=row.get("when", ""),
            kind=row.get("kind", ""),
            source=row.get("source", ""),
            destination=row.get("destination", ""),
            amount=row.get("amount", ""),
            reference=row.get("reference", ""),
        )
        for row in data.get("recent") or []
    ]
    return Wallet(
        team_id=int(data.get("team_id", team_id)),
        known=bool(data.get("known", False)),
        has_ledger=bool(wallet.get("has_ledger", False)),
        balance=wallet.get("balance"),
        recent=recent,
    )


def add_credit(team_id: int, org_id: str, amount_usd: str, reason: str, idempotency_key: str) -> CreditResult:
    # Credits the organization balance that all of its teams spend from.
    url, token = _config()
    try:
        response = httpx.post(
            f"{url}/internal/accounts/{org_id}/credits",
            headers=_auth_headers(token, {IDEMPOTENCY_KEY_HEADER: idempotency_key, INTERNAL_ACTOR_HEADER: ADMIN_ACTOR}),
            json={"amount_usd": amount_usd, "reason": reason},
            timeout=INTERNAL_API_TIMEOUT_SECONDS,
            trust_env=False,
        )
    except httpx.HTTPError as exc:
        raise AIGatewayInternalError(f"credit request failed: {exc}") from exc

    if response.status_code >= 400:
        raise AIGatewayInternalError(_error_detail(response))

    try:
        data = response.json()
    except ValueError as exc:
        raise AIGatewayInternalError(f"credit response was not valid JSON: {exc}") from exc
    # A 2xx with a partial body would otherwise coerce to empty strings and surface
    # as "Added $ … New balance: $." in the admin. balance_usd may legitimately be
    # "0", so presence-check it rather than truthiness.
    if not data.get("entry_id") or data.get("balance_usd") is None:
        raise AIGatewayInternalError("credit response missing required fields (entry_id/balance_usd)")
    return CreditResult(
        team_id=int(data.get("team_id", team_id)),
        entry_id=data.get("entry_id", ""),
        amount_usd=data.get("amount_usd", ""),
        balance_usd=data.get("balance_usd", ""),
        duplicate=bool(data.get("duplicate", False)),
    )


def report_spend(wallet_team_id: int, body: dict[str, Any]) -> ReportedSpendResponse:
    url, token = _config()
    response = httpx.post(
        f"{url}/internal/teams/{wallet_team_id}/reported-spend",
        headers=_auth_headers(token, {INTERNAL_ACTOR_HEADER: TASKS_COMPUTE_ACTOR}),
        json=body,
        timeout=REPORTED_SPEND_TIMEOUT_SECONDS,
        trust_env=False,
    )
    try:
        parsed: Any = response.json()
    except ValueError:
        parsed = None
    return ReportedSpendResponse(
        status_code=response.status_code,
        body=parsed if isinstance(parsed, dict) else None,
        text=response.text,
    )


@dataclasses.dataclass(frozen=True)
class OrgProductSpend:
    product: str
    spend_usd: str
    free_usd: str


@dataclasses.dataclass(frozen=True)
class OrgSpend:
    balance_usd: str
    spend_usd: str
    free_usd: str
    products: list[OrgProductSpend]
    truncated: bool


def get_org_spend(org_id: str, start: date, end: date) -> OrgSpend:
    """An organization's balance now, and the spend billed to it on the UTC days in [start, end)."""
    url, token = _config()
    try:
        response = httpx.get(
            f"{url}/internal/accounts/{org_id}/spend",
            headers=_auth_headers(token, {INTERNAL_ACTOR_HEADER: ADMIN_ACTOR}),
            params={"start": start.isoformat(), "end": end.isoformat()},
            timeout=USAGE_REPORT_TIMEOUT_SECONDS,
            trust_env=False,
        )
    except httpx.HTTPError as exc:
        raise AIGatewayInternalError(f"organization spend read failed: {exc}") from exc
    if response.status_code >= 400:
        raise AIGatewayInternalError(f"organization spend read failed: {_error_detail(response)}")
    try:
        data: Any = response.json()
    except ValueError as exc:
        raise AIGatewayInternalError(f"organization spend read failed: {exc}") from exc
    if not isinstance(data, dict):
        raise AIGatewayInternalError("organization spend response was not an object")
    for field in ("balance_usd", "spend_usd", "free_usd"):
        if not isinstance(data.get(field), str):
            raise AIGatewayInternalError(f"organization spend response had no {field}")
    products = data.get("products")
    if not isinstance(products, list):
        raise AIGatewayInternalError("organization spend response had no products")
    return OrgSpend(
        balance_usd=data["balance_usd"],
        spend_usd=data["spend_usd"],
        free_usd=data["free_usd"],
        products=[
            OrgProductSpend(
                product=str(row.get("product", "")),
                spend_usd=str(row.get("spend_usd", "0")),
                free_usd=str(row.get("free_usd", "0")),
            )
            for row in products
            if isinstance(row, dict)
        ],
        truncated=bool(data.get("truncated", False)),
    )


@dataclasses.dataclass(frozen=True)
class OrgLedgerRow:
    when: str
    kind: str
    team_id: int | None
    amount_usd: str
    list_cost_usd: str | None
    charge_kind: str
    pool_type: str
    reference: str | None


@dataclasses.dataclass(frozen=True)
class OrgLedgerPage:
    rows: list[OrgLedgerRow]
    next_cursor: str | None


def _org_ledger_row(row: Any) -> OrgLedgerRow:
    # A value of the wrong type is named by its type alone, so the wallet never renders its contents.
    if not isinstance(row, dict):
        raise AIGatewayInternalError(
            f"organization ledger response had a row that is not an object, got {type(row).__name__}"
        )
    for field in ("when", "kind", "amount_usd"):
        if not isinstance(row.get(field), str):
            raise AIGatewayInternalError(f"organization ledger response had a row with no {field}")
    team_id = row.get("team_id")
    if team_id is not None and (isinstance(team_id, bool) or not isinstance(team_id, int)):
        raise AIGatewayInternalError(
            f"organization ledger response had a team_id that is not an integer, got {type(team_id).__name__}"
        )
    for field in ("list_cost_usd", "charge_kind", "pool_type", "reference"):
        if row.get(field) is not None and not isinstance(row[field], str):
            raise AIGatewayInternalError(
                f"organization ledger response had a {field} that is not a string, got {type(row[field]).__name__}"
            )
    return OrgLedgerRow(
        when=row["when"],
        kind=row["kind"],
        team_id=team_id,
        amount_usd=row["amount_usd"],
        list_cost_usd=row.get("list_cost_usd"),
        charge_kind=row.get("charge_kind") or "",
        pool_type=row.get("pool_type") or "",
        reference=row.get("reference"),
    )


def get_org_ledger(org_id: str, limit: int, cursor: str | None) -> OrgLedgerPage:
    """One page of an organization's ledger entries, newest first. `cursor` is the previous page's `next_cursor`."""
    url, token = _config()
    params = {"limit": str(limit)}
    if cursor:
        params["cursor"] = cursor
    try:
        response = httpx.get(
            f"{url}/internal/accounts/{org_id}/ledger",
            headers=_auth_headers(token, {INTERNAL_ACTOR_HEADER: ADMIN_ACTOR}),
            params=params,
            timeout=INTERNAL_API_TIMEOUT_SECONDS,
            trust_env=False,
        )
    except httpx.HTTPError as exc:
        raise AIGatewayInternalError(f"organization ledger read failed: {exc}") from exc
    if response.status_code >= 400:
        raise AIGatewayInternalError(f"organization ledger read failed: {_error_detail(response)}")
    try:
        data: Any = response.json()
    except ValueError as exc:
        raise AIGatewayInternalError(f"organization ledger read failed: {exc}") from exc
    if not isinstance(data, dict):
        raise AIGatewayInternalError("organization ledger response was not an object")
    rows = data.get("rows")
    if not isinstance(rows, list):
        raise AIGatewayInternalError("organization ledger response had no rows")
    next_cursor = data.get("next_cursor")
    if next_cursor is not None and not isinstance(next_cursor, str):
        raise AIGatewayInternalError(
            f"organization ledger response had a next_cursor that is not a string, got {type(next_cursor).__name__}"
        )
    return OrgLedgerPage(rows=[_org_ledger_row(row) for row in rows], next_cursor=next_cursor or None)


@dataclasses.dataclass(frozen=True)
class AdminAction:
    seq: int
    when: str
    actor: str
    action: str
    target: str
    status: str
    reason: str


@dataclasses.dataclass(frozen=True)
class AdminActionsPage:
    rows: list[AdminAction]
    next_cursor: str | None


def list_admin_actions(
    *,
    action_prefix: str = "",
    actor: str = "",
    target: str = "",
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int,
    cursor: str | None = None,
) -> AdminActionsPage:
    """One page of the manual admin writes created in [start, end), newest first. Every full page has a
    `next_cursor`, so the page after the last can be empty."""
    url, token = _config()
    params = {"limit": str(limit)}
    # The gateway reads an empty value as no filter, so an empty filter sends no parameter.
    for name, value in (
        ("action_prefix", action_prefix),
        ("actor", actor),
        ("target", target),
        ("from", _rfc3339(start, "start")),
        ("to", _rfc3339(end, "end")),
        ("cursor", cursor or ""),
    ):
        if value:
            params[name] = value
    try:
        response = httpx.get(
            f"{url}/internal/admin/api/actions",
            headers=_auth_headers(token, {INTERNAL_ACTOR_HEADER: ADMIN_ACTOR}),
            params=params,
            timeout=INTERNAL_API_TIMEOUT_SECONDS,
            trust_env=False,
        )
    except httpx.HTTPError as exc:
        raise AIGatewayInternalError(f"admin actions read failed: {exc}") from exc
    if response.status_code >= 400:
        raise AIGatewayInternalError(f"admin actions read failed: {_error_detail(response)}")
    try:
        data: Any = response.json()
    except ValueError as exc:
        raise AIGatewayInternalError(f"admin actions read failed: {exc}") from exc
    if not isinstance(data, dict):
        raise AIGatewayInternalError("admin actions response was not an object")
    rows = data.get("rows")
    if not isinstance(rows, list):
        raise AIGatewayInternalError("admin actions response had no rows")
    next_cursor = data.get("next_cursor")
    if next_cursor is not None and not isinstance(next_cursor, str):
        raise AIGatewayInternalError(
            f"admin actions response had a next_cursor that is not a string, got {type(next_cursor).__name__}"
        )
    return AdminActionsPage(rows=[_admin_action(row) for row in rows], next_cursor=next_cursor or None)


def _rfc3339(value: datetime | None, name: str) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        raise ValueError(f"{name} must have a timezone, got {value!r}")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _admin_action(row: Any) -> AdminAction:
    # A value of the wrong type is named by its type alone: it can be a snapshot the page must not show.
    if not isinstance(row, dict):
        raise AIGatewayInternalError(
            f"admin actions response had a row that is not an object, got {type(row).__name__}"
        )
    seq = row.get("seq")
    # bool is an int subclass, and a true seq would read as 1.
    if isinstance(seq, bool) or not isinstance(seq, int):
        raise AIGatewayInternalError(
            f"admin actions response had a row with a seq that is not an integer, got {type(seq).__name__}"
        )
    for field in ("when", "actor", "action", "status"):
        if not isinstance(row.get(field), str) or not row[field]:
            raise AIGatewayInternalError(f"admin actions response had no {field} for seq {seq}")
    # The gateway leaves out a target or a reason that the write did not store.
    for field in ("target", "reason"):
        if not isinstance(row.get(field, ""), str):
            raise AIGatewayInternalError(
                f"admin actions response had a {field} that is not a string for seq {seq}, got {type(row[field]).__name__}"
            )
    return AdminAction(
        seq=seq,
        when=row["when"],
        actor=row["actor"],
        action=row["action"],
        target=row.get("target", ""),
        status=row["status"],
        reason=row.get("reason", ""),
    )


@dataclasses.dataclass(frozen=True)
class PricingPolicy:
    product: str
    kind: str
    rate_bps: int | None


def get_pricing_policies() -> list[PricingPolicy]:
    """The pricing rule in effect for each product that has one."""
    url, token = _config()
    try:
        response = httpx.get(
            f"{url}/internal/admin/api/pricing-policies",
            headers=_auth_headers(token, {INTERNAL_ACTOR_HEADER: ADMIN_ACTOR}),
            timeout=INTERNAL_API_TIMEOUT_SECONDS,
            trust_env=False,
        )
    except httpx.HTTPError as exc:
        raise AIGatewayInternalError(f"pricing policies read failed: {exc}") from exc
    if response.status_code >= 400:
        raise AIGatewayInternalError(f"pricing policies read failed: {_error_detail(response)}")
    try:
        data: Any = response.json()
    except ValueError as exc:
        raise AIGatewayInternalError(f"pricing policies read failed: {exc}") from exc
    if not isinstance(data, dict):
        raise AIGatewayInternalError("pricing policies response was not an object")
    rows = data.get("policies")
    if not isinstance(rows, list):
        raise AIGatewayInternalError("pricing policies response had no policies")
    return [_pricing_policy(row) for row in rows]


def _pricing_policy(row: Any) -> PricingPolicy:
    if not isinstance(row, dict):
        raise AIGatewayInternalError("pricing policies response had a policy that was not an object")
    product, kind, rate_bps = row.get("product"), row.get("kind"), row.get("rate_bps")
    if not isinstance(product, str) or not product:
        raise AIGatewayInternalError("pricing policies response had a policy with no product")
    if not isinstance(kind, str) or not kind:
        raise AIGatewayInternalError(f"pricing policies response had no kind for {product}")
    # bool is an int subclass, and a true rate would read as 1 basis point.
    if rate_bps is not None and (isinstance(rate_bps, bool) or not isinstance(rate_bps, int)):
        raise AIGatewayInternalError(f"pricing policies response had an invalid rate_bps for {product}")
    return PricingPolicy(product=product, kind=kind, rate_bps=rate_bps)


@dataclasses.dataclass(frozen=True)
class UsageReportPage:
    rows: list[dict[str, Any]]
    truncated: bool
    next_cursor: str | None


def get_usage_report(params: dict[str, str]) -> UsageReportPage:
    url, token = _config()
    try:
        response = httpx.get(
            f"{url}/internal/usage/report",
            headers=_auth_headers(token, {INTERNAL_ACTOR_HEADER: TASKS_COMPUTE_ACTOR}),
            params=params,
            timeout=USAGE_REPORT_TIMEOUT_SECONDS,
            trust_env=False,
        )
    except httpx.HTTPError as exc:
        raise AIGatewayInternalError(f"usage report read failed: {exc}") from exc
    if response.status_code >= 400:
        raise AIGatewayInternalError(f"usage report read failed: {_error_detail(response)}")
    try:
        data: Any = response.json()
    except ValueError as exc:
        raise AIGatewayInternalError(f"usage report read failed: {exc}") from exc
    if not isinstance(data, dict):
        raise AIGatewayInternalError("usage report response was not an object")
    rows = data.get("rows")
    if not isinstance(rows, list):
        raise AIGatewayInternalError("usage report response had no rows")
    truncated = data.get("truncated")
    if not isinstance(truncated, bool):
        raise AIGatewayInternalError("usage report response had no truncated flag")
    cursor = data.get("next_cursor")
    if cursor is not None and not isinstance(cursor, str):
        raise AIGatewayInternalError("usage report response had an invalid cursor")
    return UsageReportPage(
        rows=[row for row in rows if isinstance(row, dict)],
        truncated=truncated,
        next_cursor=cursor,
    )


def get_usage_report_rows(params: dict[str, str]) -> list[dict[str, Any]]:
    page_params = {**params, "order_by": "key"}
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    while True:
        page = get_usage_report(page_params)
        rows.extend(page.rows)
        if not page.truncated:
            return rows
        if not page.next_cursor:
            raise AIGatewayInternalError("usage report is truncated but returned no cursor")
        if page.next_cursor in seen:
            raise AIGatewayInternalError("usage report returned a repeated cursor")
        seen.add(page.next_cursor)
        page_params = {**params, "order_by": "key", "cursor": page.next_cursor}


def _error_detail(response: httpx.Response) -> str:
    try:
        body: Any = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    # Only the gateway's own error text. A body without one can hold values no caller should show.
    if isinstance(body, dict):
        for key in ("error", "message"):
            if isinstance(body.get(key), str) and body[key]:
                return body[key]
    return f"HTTP {response.status_code}"
