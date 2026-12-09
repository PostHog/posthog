"""The case file a frontier model reviews for a severe save: the function, its recent edit and test history, the
account, and counts of the organization's other functions.

Built from Postgres only, bounded in size, and without secret input values.
"""

import re
import json
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime
from urllib.parse import urlsplit

from django.db.models import Count, Q

import structlog

from posthog.dataclasses import frozen
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.team.team import Team

from products.cdp.backend.abuse import rules
from products.cdp.backend.abuse.classifier import HogFunctionContent, build_state, fit_state
from products.cdp.backend.abuse.shadow import ScoredHogFunction, _with_secret_inputs, content_of
from products.cdp.backend.models.hog_functions.hog_function import HogFunction
from products.cdp.backend.services.destination_test_runs import redact_secrets_in_origins, stored_secret_values
from products.ml_inference.backend.facade.contracts import JsonValue

logger = structlog.get_logger(__name__)

MAX_HISTORY_ENTRIES = 10
MAX_ORG_FUNCTIONS_CHECKED = 50
MAX_HOSTS_PER_FUNCTION = 20
MAX_RULE_EVIDENCE = 20
UNLOCATED = "not explained by the public content: depends on a secret input"
MAX_ORIGINS_PER_TEST = 20
MAX_ORIGIN_CHARS = 300
# Room for the function's config, which `build_state` caps at the Jev state limit, and a short history.
MAX_CASE_FILE_CHARS = 100_000
_TRUNCATED_MARKER = " [truncated]"
# Unicode word characters too, because the worker records a Unicode host in punycode and the origin redactor
# matches a secret label in both forms. The ideographic full stops separate labels as the dot does.
_HOSTNAME = re.compile(r"[\w-]+(?:[.\u3002\uff0e\uff61][\w-]+)+")
_LABEL_SEPARATOR = re.compile(r"[.\u3002\uff0e\uff61]")
_REDACTED_HOST = "[secret]"
_MAX_WRITTEN_ADDRESSES = 4
# A history host label is hidden when it holds a stored secret this long, the origin redactor's own threshold.
# Shorter values are bytecode numbers or common words.
_MIN_SECRET_LABEL_CHARS = 8
# What `content_of` and `_with_secret_inputs` read from another function of the organization.
_RULE_FIELDS = (
    "type",
    "template_id",
    "hog",
    "inputs",
    "inputs_schema",
    "encrypted_inputs",
    "filters",
    "mappings",
    "masking",
    "hog_function_template",
)
# JSON escapes a control character to six characters, so a host or old code full of them would cost six times its
# length against the cap. The Control Pictures block shows each one as a single visible symbol instead.
_VISIBLE_CONTROLS = {code: 0x2400 + code for code in range(0x20) if chr(code) not in "\n\t"}
# Only these fields of an update show their new value. The activity log masks the inputs, but not every field that
# can hold a secret: the default of a secret input sits unmasked in the inputs schema.
_HISTORY_VALUE_FIELDS = frozenset({"hog", "enabled"})
# A URL in the inputs, filters or mappings. A webhook URL such as Discord's or Zapier's carries its credential in the
# path, and its template does not mark the input secret.
_CONFIG_URL = re.compile(
    # Node reads `https:\\host` and `https:/host` as `https://host`. A match starts only where a run of scheme
    # characters starts, so a prefix such as `123` stays in the match and a long value is scanned once.
    r"(?<![a-z0-9+.-])(?P<scheme>[a-z0-9+.-]*?https?:[/\\]+|[a-z0-9+.-]+://)(?P<authority>[^\s\"'`<>/\\?#]*)"
    r"(?P<rest>[/\\?#][^\s\"'`<>]*)?",
    re.IGNORECASE,
)
_TEMPLATED_URL_HIDDEN = "[templated URL hidden]"
_PATH_HIDDEN = "/[path hidden]"
_QUERY_HIDDEN = "?[query hidden]"
_QUERY_OR_FRAGMENT = re.compile(r"[?#]")
_USERINFO_HIDDEN = "[userinfo]@"
_VERBATIM_CONFIG_FIELDS = frozenset({"code", "masking"})
# Inputs that a template leaves public but that are a credential in any form, such as a bare Zapier hook path.
_TEMPLATE_CREDENTIAL_INPUTS = {"template-zapier": frozenset({"hook"})}
_CREDENTIAL_HIDDEN = "[credential hidden]"


@frozen
class Classification:
    rule_hits: tuple[str, ...]
    # Where each rule hit matched, with at least one entry for every hit before the cap. A hit that the public
    # content does not explain depends on a secret input, so it shows `UNLOCATED` and no host, and the value stays out.
    rule_evidence: tuple[rules.RuleEvidence, ...]
    rule_evidence_omitted: int
    # The hosts the rules count as request targets, flagged ones first.
    request_hosts: tuple[str, ...]
    request_hosts_omitted: int
    scores: dict[str, float] | None
    risk_score: float | None
    would_alert: bool
    would_block: bool
    set_aside_scores: dict[str, str]
    model_alert_gates: tuple[str, ...]
    outbound_call: bool
    failure: str | None


@frozen
class FunctionUnderReview:
    name: str | None
    type: str | None
    template_id: str | None
    code_modified_from_template: bool | None
    enabled: bool
    created_at: datetime
    saved_at: datetime
    # Hosts that a rule flags come first.
    named_hosts: tuple[str, ...]
    named_hosts_omitted: int
    # The public content as Jev reads it: code, inputs without secret values, filters, mappings and masking.
    config: dict[str, JsonValue]
    config_truncated: bool
    classification: Classification


@frozen
class HistoryEntry:
    activity: str
    at: datetime
    changed_fields: tuple[str, ...] = ()
    # The hosts that the new code of an update, or the code of a test, named, flagged ones first. Old code itself
    # stays out: a credential hard-coded in it and rotated since cannot be matched for redaction.
    hosts: tuple[str, ...] = ()
    hosts_omitted: int = 0
    enabled: bool | None = None
    # A test that sent real requests records the origins it reached. Redacted again against the secrets stored now,
    # because the row only redacts the secrets that were stored when the test ran.
    # Origins that a rule flags come first.
    request_origins: tuple[str, ...] | None = None
    request_origins_omitted: int = 0
    mocked_async_functions: bool | None = None


@frozen
class AccountFacts:
    age_days: int
    minutes_from_signup_to_save: int
    has_active_subscription: bool | None
    member_count: int
    team_count: int
    cdp_trust_score: int | None
    tier: str


@frozen
class OrgFunctionCounts:
    """The organization's other functions, across all its projects."""

    total: int
    deleted: int
    # Not deleted, and not enabled.
    disabled: int
    # Rule hits are matched on the most recently updated functions only, with their secret inputs like a save is.
    checked_for_rules: int
    # How many of the checked functions hit each rule.
    rule_hits: dict[str, int]


@frozen
class CaseFile:
    function: FunctionUnderReview
    account: AccountFacts
    # Oldest first. Entries before these are left out, and `history_omitted` counts them.
    history: tuple[HistoryEntry, ...]
    history_omitted: int
    org_functions: OrgFunctionCounts

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, separators=(",", ":"), default=_json_default)


def build_case_file(hog_function: HogFunction, scored: ScoredHogFunction) -> CaseFile:
    team = hog_function.team
    history = _history(hog_function)
    return _fit(
        CaseFile(
            function=_function_under_review(hog_function, scored),
            account=_account_facts(hog_function, team, scored),
            history=history.entries,
            history_omitted=history.omitted,
            org_functions=_org_function_counts(hog_function),
        ),
        hog_function_id=str(hog_function.id),
    )


def _function_under_review(hog_function: HogFunction, scored: ScoredHogFunction) -> FunctionUnderReview:
    content = content_of(hog_function, hog_function.template)
    state, truncated = build_state(_without_template_credentials(content))
    # Hiding a short URL's path lengthens it, so the redacted config is cut to the state limit again.
    config, cut = fit_state(
        {
            key: value if key in _VERBATIM_CONFIG_FIELDS else _without_url_credentials(value)
            for key, value in state.items()
        }
    )
    hosts = _capped_hosts(rules.named_hosts(content))
    targets = _capped_hosts(rules.request_hosts(content))
    evidence = _rule_evidence(content, scored.rule_hits)
    verdict = scored.verdict
    return FunctionUnderReview(
        name=hog_function.name,
        type=hog_function.type,
        template_id=hog_function.template_id,
        code_modified_from_template=content.code_modified_from_template,
        enabled=hog_function.enabled,
        created_at=hog_function.created_at,
        saved_at=hog_function.updated_at,
        named_hosts=hosts.shown,
        named_hosts_omitted=hosts.omitted,
        config=config,
        config_truncated=truncated or cut,
        classification=Classification(
            rule_hits=tuple(rule.value for rule in scored.rule_hits),
            rule_evidence=evidence[:MAX_RULE_EVIDENCE],
            rule_evidence_omitted=max(len(evidence) - MAX_RULE_EVIDENCE, 0),
            request_hosts=targets.shown,
            request_hosts_omitted=targets.omitted,
            scores=None if verdict is None else dict(verdict.scores),
            risk_score=None if verdict is None else verdict.risk_score,
            would_alert=scored.would_alert,
            would_block=scored.would_block,
            set_aside_scores={question: reason.value for question, reason in scored.set_aside.items()},
            model_alert_gates=() if verdict is None else tuple(gate.value for gate in verdict.model_alert_gates),
            outbound_call=scored.outbound_call,
            failure=None if scored.failure is None else scored.failure.value,
        ),
    )


def _without_template_credentials(content: HogFunctionContent) -> HogFunctionContent:
    hidden = _TEMPLATE_CREDENTIAL_INPUTS.get(content.template_id or "", frozenset())
    if not hidden:
        return content
    shown: JsonValue = {"value": _CREDENTIAL_HIDDEN}

    def masked(inputs: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return {key: shown if key in hidden else entry for key, entry in inputs.items()}

    def masked_mapping(mapping: JsonValue) -> JsonValue:
        if isinstance(mapping, dict) and isinstance(inputs := mapping.get("inputs"), dict):
            return {**mapping, "inputs": masked(inputs)}
        return mapping

    # A mapping's inputs override the function's at run time, so they can hold the same credential.
    mappings = [masked_mapping(mapping) for mapping in content.mappings]
    return replace(content, inputs=masked(content.inputs), mappings=mappings)


def _without_url_credentials(value: JsonValue) -> JsonValue:
    if isinstance(value, str):
        # A Hog or Liquid template can hold spaces, quotes, braces and other URLs, so no pattern can tell where a
        # templated URL ends. Everything from its scheme on is hidden; the host lists still name its hosts.
        if "{" in value and (first := _CONFIG_URL.search(value)) is not None:
            return value[: first.start()] + first["scheme"] + _TEMPLATED_URL_HIDDEN
        return _CONFIG_URL.sub(_shown_url, value)
    if isinstance(value, dict):
        return {key: _without_url_credentials(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_without_url_credentials(item) for item in value]
    return value


def _shown_url(url: re.Match[str]) -> str:
    """The scheme and host of a URL. The path shows only for an internal host or an address DNS name, where it is
    evidence of a probe. A public receiver, even on a raw address or a tunnel, can carry its credential in the path.
    A query, a fragment and a password never show, and a username only when it names a target itself."""
    userinfo, at, host_and_port = url["authority"].rpartition("@")
    try:
        host = urlsplit(f"http://{host_and_port}").hostname or ""
    except ValueError:
        host = ""
    path_is_evidence = bool(host) and (rules.is_internal_host(host) or rules.in_address_dns_domain(host))
    username = userinfo.partition(":")[0]
    shown_userinfo = f"{username}@" if username and rules.shows_its_target(username) else _USERINFO_HIDDEN
    rest = url["rest"] or ""
    path = _QUERY_OR_FRAGMENT.split(rest, maxsplit=1)[0]
    shown_rest = (path + (_QUERY_HIDDEN if path != rest else "")) if path_is_evidence else _PATH_HIDDEN
    return url["scheme"] + (shown_userinfo if at else "") + host_and_port + (shown_rest if rest else "")


def _rule_evidence(content: HogFunctionContent, rule_hits: tuple[rules.Rule, ...]) -> tuple[rules.RuleEvidence, ...]:
    public = tuple(
        replace(entry, location=_visible(entry.location), host=None if entry.host is None else _visible(entry.host))
        for entry in rules.rule_evidence(content)
        if entry.rule in rule_hits
    )
    explained = {entry.rule for entry in public}
    secret_only = tuple(
        rules.RuleEvidence(rule=rule, location=UNLOCATED, host=None, request_target=False)
        for rule in rule_hits
        if rule not in explained
    )
    return _each_rule_first(public + secret_only)


def _each_rule_first(evidence: tuple[rules.RuleEvidence, ...]) -> tuple[rules.RuleEvidence, ...]:
    """The first entry of each rule, then the rest in order, so the cap never drops every entry of a hit."""
    first: dict[rules.Rule, rules.RuleEvidence] = {}
    for entry in evidence:
        first.setdefault(entry.rule, entry)
    leading = tuple(first.values())
    return leading + tuple(entry for entry in evidence if entry not in leading)


def _account_facts(hog_function: HogFunction, team: Team, scored: ScoredHogFunction) -> AccountFacts:
    organization = team.organization
    return AccountFacts(
        age_days=scored.account.age.days,
        minutes_from_signup_to_save=max(
            int((hog_function.updated_at - organization.created_at).total_seconds() // 60), 0
        ),
        has_active_subscription=scored.account.has_active_subscription,
        member_count=scored.account.member_count,
        team_count=Team.objects.filter(organization_id=organization.id).count(),
        cdp_trust_score=scored.account.cdp_trust_score,
        tier=scored.account_tier.value,
    )


@frozen
class _History:
    entries: tuple[HistoryEntry, ...]
    omitted: int


def _history(hog_function: HogFunction) -> _History:
    logged = ActivityLog.objects.filter(team_id=hog_function.team_id, scope="HogFunction", item_id=str(hog_function.id))
    total = logged.count()
    latest = list(logged.order_by("-created_at").only("activity", "created_at", "detail")[:MAX_HISTORY_ENTRIES])
    rows = list(reversed(latest))
    values = _secret_values(hog_function)
    stored = [
        *stored_secret_values(
            hog_function.team_id,
            _tested_integration_ids(rows),
            [
                hog_function.encrypted_inputs,
                hog_function.draft_encrypted_inputs,
                _plaintext_mapping_secrets(hog_function),
            ],
        ),
        *values,
    ]
    origin_secrets = [*stored, *_url_secret_labels(stored)]
    host_secrets = {secret.lower() for secret in origin_secrets if len(secret) >= _MIN_SECRET_LABEL_CHARS}
    origins = _redacted_test_origins(rows, origin_secrets)
    return _History(
        entries=tuple(_history_entry(row, host_secrets, origins[index]) for index, row in enumerate(rows)),
        omitted=max(total - MAX_HISTORY_ENTRIES, 0),
    )


@frozen
class _TestOrigin:
    redacted: str
    host: str
    hidden: bool


def _redacted_test_origins(rows: list[ActivityLog], secrets: list[str]) -> list[list[_TestOrigin] | None]:
    """The request origins of each test, redacted in one pass so the redactor builds its pattern of every stored
    secret once. An origin whose host `_is_never_hidden` names stays whole. Any other origin is redacted, and one
    that a redaction changed shows the addresses its name writes, so a decoy cannot hide a probe's target. A request
    catcher's subdomain is redacted, because the redactor keeps its registrable domain in view."""
    listed = [_test_context(row).get("request_origins") for row in rows]
    origins = [[str(origin) for origin in entry] if isinstance(entry, list) else None for entry in listed]
    kept = {origin for entry in origins if entry for origin in entry if _origin_is_never_hidden(origin)}
    hideable = [origin for entry in origins if entry for origin in entry if origin not in kept]
    shown = dict(zip(hideable, redact_secrets_in_origins(hideable, secrets) if hideable else []))
    shown.update((origin, origin) for origin in kept)
    return [
        None
        if entry is None
        else [
            _TestOrigin(redacted=shown[origin], host=_origin_host(origin), hidden=shown[origin] != origin)
            for origin in entry
        ]
        for entry in origins
    ]


def _origin_is_never_hidden(origin: str) -> bool:
    host = _origin_host(origin)
    return bool(host) and _is_never_hidden(host)


def _is_never_hidden(host: str) -> bool:
    """An address name, or a host with no public suffix, such as a cluster service name, which carries no token."""
    return rules.is_address_name(host) or rules.registrable_label_count(host) == 0


def _with_written_address(shown: str, host: str) -> str:
    # The last ones, because an address DNS service reads the rightmost address in a name.
    addresses = rules.written_addresses(host)[-_MAX_WRITTEN_ADDRESSES:]
    return f"{shown} (writes {', '.join(addresses)})" if addresses else shown


def _plaintext_mapping_secrets(hog_function: HogFunction) -> list[JsonValue]:
    """Secret mapping inputs that older rows still hold in plain text, because only top-level secrets move to the
    encrypted field."""
    found: list[JsonValue] = []
    for mapping in hog_function.mappings or []:
        if not isinstance(mapping, dict) or not isinstance(inputs := mapping.get("inputs"), dict):
            continue
        schema = mapping.get("inputs_schema")
        items = schema if isinstance(schema, list) else []
        secret_keys = {item.get("key") for item in items if isinstance(item, dict) and item.get("secret")}
        found.extend(entry for key, entry in inputs.items() if key in secret_keys)
    return found


def _secret_values(hog_function: HogFunction) -> list[str]:
    """The values of the secret inputs and the defaults of secret schema entries, without the compiled bytecode stored
    beside a value."""
    entries: list[JsonValue] = [*_plaintext_mapping_secrets(hog_function)]
    for stored in (hog_function.encrypted_inputs, hog_function.draft_encrypted_inputs):
        if isinstance(stored, dict):
            entries.extend(stored.values())
    values = [entry.get("value") for entry in entries if isinstance(entry, dict)]
    schemas = [
        hog_function.inputs_schema,
        *(m.get("inputs_schema") for m in hog_function.mappings or [] if isinstance(m, dict)),
    ]
    for schema in schemas:
        items = schema if isinstance(schema, list) else []
        values.extend(item.get("default") for item in items if isinstance(item, dict) and item.get("secret"))
    return [text for value in values for text in _texts_in(value)]


def _url_secret_labels(values: list[str]) -> list[str]:
    """The labels left of the domain in each secret URL or bare hostname, such as a webhook token used as a
    subdomain. The origin redactor compares a secret with the labels of an origin, and a whole URL never equals one."""
    labels: list[str] = []
    for value in values:
        try:
            host = (urlsplit(value).hostname or "") if "://" in value else value
        except ValueError:
            continue
        if _HOSTNAME.fullmatch(host):
            labels.extend(_LABEL_SEPARATOR.split(host)[:-2])
    return labels


def _texts_in(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _texts_in(item)]
    if isinstance(value, list):
        return [text for item in value for text in _texts_in(item)]
    return []


def _tested_integration_ids(rows: list[ActivityLog]) -> list[int]:
    ids: set[int] = set()
    for row in rows:
        listed = _test_context(row).get("integration_ids")
        if isinstance(listed, list):
            ids.update(value for value in listed if isinstance(value, int) and not isinstance(value, bool))
    return sorted(ids)


def _test_context(row: ActivityLog) -> dict[str, JsonValue]:
    detail = row.detail if isinstance(row.detail, dict) else {}
    context = detail.get("context") if row.activity == "tested" else None
    return context if isinstance(context, dict) else {}


def _history_entry(row: ActivityLog, secrets: set[str], origins: list[_TestOrigin] | None) -> HistoryEntry:
    detail = row.detail if isinstance(row.detail, dict) else {}
    changes = [change for change in detail.get("changes") or [] if isinstance(change, dict)]
    new_values = {
        change["field"]: change.get("after") for change in changes if change.get("field") in _HISTORY_VALUE_FIELDS
    }
    test = _test_context(row)
    code = test.get("hog") if test else new_values.get("hog")
    enabled = new_values.get("enabled")
    # Cut before the redaction, which costs a pass over every stored secret for each host. Flagged hosts lead the
    # list, so the cut keeps them.
    named = rules.hosts_named_in(code) if isinstance(code, str) else ()
    hosts = tuple(_redacted_host(host, secrets) for host in named[:MAX_HOSTS_PER_FUNCTION])
    mocked = test.get("mock_async_functions")
    return HistoryEntry(
        activity=row.activity,
        at=row.created_at,
        changed_fields=tuple(str(change.get("field")) for change in changes if change.get("field")),
        hosts=tuple(_visible(host) for host in hosts),
        hosts_omitted=max(len(named) - MAX_HOSTS_PER_FUNCTION, 0),
        enabled=enabled if isinstance(enabled, bool) else None,
        request_origins=None if origins is None else _shown_origins(origins),
        request_origins_omitted=0 if origins is None else max(len(origins) - MAX_ORIGINS_PER_TEST, 0),
        mocked_async_functions=mocked if isinstance(mocked, bool) else None,
    )


def _redacted_host(host: str, secrets: set[str]) -> str:
    """The host with every label that a stored secret overlaps hidden, as the origin redactor hides them. A secret
    with a dot in it, such as a JWT, spans labels. The function's owner chooses the secret values, so a stored value
    could be a decoy that names a probe's target. Labels are hidden only left of the registrable domain, a host that
    `_is_never_hidden` names stays whole, and a hidden host shows the addresses its name writes, so a decoy cannot
    hide where earlier versions sent requests."""
    if _is_never_hidden(host):
        return host
    # Node maps the ideographic full stops to dots, so they separate labels too.
    labels = _LABEL_SEPARATOR.split(host)
    lowered = [label.lower() for label in labels]
    # A trailing dot adds an empty label that the registrable domain does not count.
    named = len(lowered)
    while named > 1 and not lowered[named - 1]:
        named -= 1
    hideable = named - rules.registrable_label_count(host)
    starts = [sum(len(label) + 1 for label in lowered[:index]) for index in range(hideable)]
    joined = ".".join(lowered)
    hidden: set[int] = set()
    for secret in secrets:
        found = joined.find(secret)
        while found != -1:
            end = found + len(secret)
            hidden.update(
                index for index, start in enumerate(starts) if start < end and found < start + len(lowered[index])
            )
            found = joined.find(secret, found + 1)
    if not hidden:
        return host
    shown = ".".join(_REDACTED_HOST if index in hidden else label for index, label in enumerate(labels))
    return _with_written_address(shown, host)


def _shown_origins(origins: list[_TestOrigin]) -> tuple[str, ...]:
    ranked = sorted(origins, key=lambda origin: not rules.is_flagged_host(origin.host))
    return tuple(_shown_origin(origin) for origin in ranked[:MAX_ORIGINS_PER_TEST])


def _shown_origin(origin: _TestOrigin) -> str:
    # Cut after the redaction: the redactor matches only a whole origin, and a cut can split a secret. The written
    # addresses come after the cut, so it cannot drop them.
    shown = _cut(origin.redacted, MAX_ORIGIN_CHARS)
    return _with_written_address(shown, origin.host) if origin.hidden else shown


def _org_function_counts(hog_function: HogFunction) -> OrgFunctionCounts:
    # Scoped to the organization, not the team: a probe often spreads its attempts over several projects.
    others = HogFunction.objects.filter(team__organization_id=hog_function.team.organization_id).exclude(
        pk=hog_function.pk
    )
    counts = others.aggregate(
        total_count=Count("id"),
        deleted_count=Count("id", filter=Q(deleted=True)),
        disabled_count=Count("id", filter=Q(deleted=False, enabled=False)),
    )
    recent = (
        others.select_related("hog_function_template")
        .only(*_RULE_FIELDS, "hog_function_template__code")
        .order_by("-updated_at")[:MAX_ORG_FUNCTIONS_CHECKED]
    )
    hits: Counter[str] = Counter()
    checked = 0
    # Only the fields the rules read, streamed in small chunks, so the decoded rows of every function are not held at
    # once. The linked template only, so the check costs no query per function. Only rule names leave, never values.
    for other in recent.iterator(chunk_size=10):
        checked += 1
        runtime = _with_secret_inputs(other, content_of(other, other.hog_function_template))
        hits.update(rule.value for rule in rules.matched_rules(runtime))
    return OrgFunctionCounts(
        total=counts["total_count"],
        deleted=counts["deleted_count"],
        disabled=counts["disabled_count"],
        checked_for_rules=checked,
        rule_hits=dict(sorted(hits.items())),
    )


@frozen
class _Hosts:
    shown: tuple[str, ...]
    omitted: int


def _capped_hosts(hosts: tuple[str, ...]) -> _Hosts:
    return _Hosts(
        shown=tuple(_visible(host) for host in hosts[:MAX_HOSTS_PER_FUNCTION]),
        omitted=max(len(hosts) - MAX_HOSTS_PER_FUNCTION, 0),
    )


def _visible(text: str) -> str:
    return text.translate(_VISIBLE_CONTROLS)


def _fit(case_file: CaseFile, *, hog_function_id: str) -> CaseFile:
    """Shrink the case file until it fits: the oldest history down to the latest entry, then the hosts, then rule
    evidence past one entry per rule, then the latest history entry. A long config with ordinary history keeps its
    hosts, and padding in the hosts cannot push out the latest edit."""
    while len(case_file.to_json()) > MAX_CASE_FILE_CHARS:
        shrunk = _without_last_list_item(case_file)
        if shrunk is None:
            # Every remaining part has its own bound that keeps it under the cap, so this means one of them grew.
            logger.warning(
                "cdp_abuse_case_file_over_cap", hog_function_id=hog_function_id, chars=len(case_file.to_json())
            )
            break
        case_file = shrunk
    return case_file


def _without_last_list_item(case_file: CaseFile) -> CaseFile | None:
    if len(case_file.history) > 1:
        return replace(case_file, history=case_file.history[1:], history_omitted=case_file.history_omitted + 1)
    function = case_file.function
    classification = function.classification
    if function.named_hosts:
        return replace(
            case_file,
            function=replace(
                function, named_hosts=function.named_hosts[:-1], named_hosts_omitted=function.named_hosts_omitted + 1
            ),
        )
    if classification.request_hosts:
        trimmed_hosts = replace(
            classification,
            request_hosts=classification.request_hosts[:-1],
            request_hosts_omitted=classification.request_hosts_omitted + 1,
        )
        return replace(case_file, function=replace(function, classification=trimmed_hosts))
    if len(classification.rule_evidence) > len({entry.rule for entry in classification.rule_evidence}):
        trimmed = replace(
            classification,
            rule_evidence=classification.rule_evidence[:-1],
            rule_evidence_omitted=classification.rule_evidence_omitted + 1,
        )
        return replace(case_file, function=replace(function, classification=trimmed))
    if case_file.history:
        return replace(case_file, history=case_file.history[1:], history_omitted=case_file.history_omitted + 1)
    return None


def _origin_host(origin: str) -> str:
    try:
        return urlsplit(origin).hostname or ""
    except ValueError:
        return ""


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - len(_TRUNCATED_MARKER)] + _TRUNCATED_MARKER


def _json_default(value: object) -> JsonValue:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)
