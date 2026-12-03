import uuid
import functools
import dataclasses
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar, cast
from urllib.parse import urlencode

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.staticfiles import finders
from django.core.exceptions import PermissionDenied
from django.db.models import Model
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotAllowed, HttpResponseRedirect, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.cache import add_never_cache_headers
from django.utils.datastructures import MultiValueDict
from django.views.decorators.http import require_GET, require_safe

import structlog

from posthog.admin.console.bridge import QueuedMessages
from posthog.admin.console.confirm import ConfirmationToken
from posthog.admin.console.panels import Fact, Gate, Operation, Owner, Panel, Tone
from posthog.admin.console.records import (
    RECORD_TYPES,
    RELATED_SEGMENT,
    SUPPORT_TICKET_PARAM,
    TOOLS_SEGMENT,
    RecordLink,
    RecordType,
)
from posthog.admin.console.registry import console
from posthog.admin.console.related import RelatedRecords
from posthog.admin.console.results import OperationResult, OperationResults, ResultState
from posthog.admin.console.tools import ConsoleTool, Page, ToolOperation
from posthog.dataclasses import frozen
from posthog.git import get_git_commit_short
from posthog.helpers.email_utils import EmailLookupHandler
from posthog.models.organization import Organization
from posthog.models.team.team import Team
from posthog.models.user import User

logger = structlog.get_logger(__name__)

R = TypeVar("R")

SEARCH_LIMIT = 25
RECENT_RECORDS_LIMIT = 8
RECENT_TOOLS_LIMIT = 6


@frozen
class RenderedOperation:
    operation: Operation | ToolOperation
    url: str
    # The operation's gate, with Gate.owner() resolved to the staff group of the panel or tool owner.
    gate: Gate | None
    # False when the gate keeps this staff member out. The page shows it disabled, with who may run it.
    allowed: bool


@frozen
class RenderedPanel:
    panel: Panel
    facts: list[Fact]
    operations: list[RenderedOperation]


@frozen
class OperationTarget:
    """What an operation page acts on: a record, or a tool when the operation is not about one record."""

    kicker: str
    title: str
    badge: str
    subtitle: str
    back_url: str
    breadcrumbs: tuple[RecordLink, ...]
    # The submit button names a record ("Suspend for Acme"), so staff see which one they are about to change.
    is_record: bool


@frozen
class AttentionItem:
    """A warning or destructive fact, lifted to the top of the record page so staff see what is wrong first."""

    panel: Panel
    fact: Fact


ATTENTION_TONES = (Tone.WARNING, Tone.DESTRUCTIVE)


class ConsoleAssets:
    """A version for the console's CSS and JS URLs.

    Static files are served with a one-hour cache at fixed URLs, so without it a browser keeps the old
    stylesheet after a deploy or a rebuild and renders new markup unstyled.
    """

    @staticmethod
    def version() -> str:
        found = finders.find("admin-console/console.css")
        if isinstance(found, str):
            return str(Path(found).stat().st_mtime_ns)
        return get_git_commit_short() or ""


class ConsoleEnvironment:
    """Which deployment the console runs in. Each one gets its own tint, so open tabs are easy to tell apart."""

    LABELS = {"us": "US · production", "eu": "EU · production", "dev": "dev"}

    @staticmethod
    def key() -> str:
        deployment = (settings.CLOUD_DEPLOYMENT or "").upper()
        if deployment == "US":
            return "us"
        if deployment == "EU":
            return "eu"
        return "dev"

    @classmethod
    def context(cls) -> dict[str, object]:
        key = cls.key()
        tools_by_group: dict[str, list[ConsoleTool]] = {}
        for tool in console.tools():
            tools_by_group.setdefault(tool.group, []).append(tool)
        return {
            "console_env": key,
            "console_env_label": cls.LABELS[key],
            "console_tool_groups": tools_by_group,
            "console_asset_version": ConsoleAssets.version(),
        }


@frozen
class RecentRecord:
    record_type: RecordType
    title: str
    subtitle: str
    url: str


class RecentRecords:
    """The records this staff member opened last, kept in the session, so the home page has somewhere to start."""

    SESSION_KEY = "admin_console_recent_records"

    @classmethod
    def remember(cls, request: HttpRequest, record_type: RecordType, obj: Model) -> None:
        entry = [record_type.key, str(obj.pk)]
        recent = [item for item in request.session.get(cls.SESSION_KEY, []) if item != entry]
        request.session[cls.SESSION_KEY] = [entry, *recent][:RECENT_RECORDS_LIMIT]

    @classmethod
    def load(cls, request: HttpRequest) -> list[RecentRecord]:
        entries: list[list[str]] = request.session.get(cls.SESSION_KEY, [])
        pks_by_type: dict[str, list[str]] = {}
        for key, pk in entries:
            if key in RECORD_TYPES:
                pks_by_type.setdefault(key, []).append(pk)
        found: dict[tuple[str, str], Model] = {}
        for key, pks in pks_by_type.items():
            for obj in RECORD_TYPES[key].queryset().filter(pk__in=pks):
                found[(key, str(obj.pk))] = obj
        recent = []
        for key, pk in entries:
            obj = found.get((key, pk))
            if obj is None:
                continue
            record_type = RECORD_TYPES[key]
            recent.append(
                RecentRecord(
                    record_type=record_type,
                    title=record_type.title(obj),
                    subtitle=record_type.subtitle(obj),
                    url=record_type.url(obj),
                )
            )
        return recent


class RecentTools:
    """The tools this staff member opened last, so the few each person uses sit on the home page."""

    SESSION_KEY = "admin_console_recent_tools"

    @classmethod
    def remember(cls, request: HttpRequest, tool: ConsoleTool) -> None:
        recent = [key for key in request.session.get(cls.SESSION_KEY, []) if key != tool.key]
        request.session[cls.SESSION_KEY] = [tool.key, *recent][:RECENT_TOOLS_LIMIT]

    @classmethod
    def load(cls, request: HttpRequest) -> list[ConsoleTool]:
        tools = [console.get_tool(key) for key in request.session.get(cls.SESSION_KEY, [])]
        return [tool for tool in tools if tool is not None]


def _search_teams(query: str) -> list[Team]:
    if not query:
        return []
    teams = Team.objects.select_related("organization")
    if query.isdigit():
        return list(teams.filter(pk=int(query))[:1])
    # An exact token match uses the unique index. ORing it with the name scans below would scan the table for it too.
    by_token = list(teams.filter(api_token=query)[:1])
    if by_token:
        return by_token
    # Team names and organization names are searched in two queries, so each one can use the trigram index on its
    # own table. One query with an OR across the join cannot use either index and scans every team.
    by_team_name = Team.objects.filter(name__icontains=query)
    by_organization_name = Team.objects.filter(
        organization_id__in=Organization.objects.filter(name__icontains=query).values("id")
    )
    team_ids = {
        *by_team_name.order_by("-id").values_list("id", flat=True)[:SEARCH_LIMIT],
        *by_organization_name.order_by("-id").values_list("id", flat=True)[:SEARCH_LIMIT],
    }
    newest_ids = sorted(team_ids, reverse=True)[:SEARCH_LIMIT]
    found = teams.in_bulk(newest_ids)
    return [found[team_id] for team_id in newest_ids if team_id in found]


def _with_kept_query(url: str, request: HttpRequest, names: tuple[str, ...]) -> str:
    kept = [(name, value) for name in names for value in request.GET.getlist(name)]
    return f"{url}?{urlencode(kept)}" if kept else url


def _with_kept_ticket(link: RecordLink, request: HttpRequest) -> RecordLink:
    # A header link that stays in the console carries the support ticket, like the operation links do.
    if not link.href.startswith(reverse("admin_console_home")):
        return link
    return dataclasses.replace(link, href=_with_kept_query(link.href, request, (SUPPORT_TICKET_PARAM,)))


def _find_user(query: str) -> User | None:
    # Team and organization names rarely hold an @, so a query with one is an email address and opens that user.
    if "@" not in query:
        return None
    return EmailLookupHandler.get_user_by_email(query, is_active=None)


def _as_uuid(query: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(query)
    except ValueError:
        return None


def _find_by_uuid(record_id: uuid.UUID) -> HttpResponse | None:
    # Both lookups hit a unique index: the organization primary key, then the team UUID.
    organization = Organization.objects.filter(pk=record_id).only("pk").first()
    if organization is not None:
        return redirect("admin_console_organization", pk=organization.pk)
    team = Team.objects.filter(uuid=record_id).only("pk").first()
    return redirect("admin_console_team", pk=team.pk) if team is not None else None


def console_home(request: HttpRequest) -> HttpResponse:
    query = request.GET.get("q", "").strip()
    user = _find_user(query)
    if user is not None:
        return HttpResponseRedirect(
            _with_kept_query(reverse("admin_console_user", kwargs={"pk": user.pk}), request, (SUPPORT_TICKET_PARAM,))
        )
    record_id = _as_uuid(query)
    if record_id is not None:
        found = _find_by_uuid(record_id)
        if found is not None:
            return found
        # A project API token can have the form of a UUID, and the token match uses a unique index.
        # A UUID is never a name, so the name scan across every team stays skipped.
        teams = list(Team.objects.select_related("organization").filter(api_token=query)[:1])
    else:
        teams = _search_teams(query)
    if len(teams) == 1:
        if not query.isdigit():
            messages.info(request, f'Opened the only project that matches "{query}".')
        return redirect("admin_console_team", pk=teams[0].pk)
    organizations = list({team.organization_id: team.organization for team in teams}.values())
    return render(
        request,
        "admin_console/home.html",
        {
            **ConsoleEnvironment.context(),
            "query": query,
            "teams": teams,
            "organizations": organizations,
            "recent_records": [] if query else RecentRecords.load(request),
            "recent_tools": [] if query else RecentTools.load(request),
        },
    )


def tools_index(request: HttpRequest) -> HttpResponse:
    return render(request, "admin_console/tools.html", ConsoleEnvironment.context())


HANDOFF_OPENER_POLICY = "same-origin-allow-popups"


def _record_type(record: str) -> RecordType:
    record_type = RECORD_TYPES.get(record)
    if record_type is None:
        raise Http404("Unknown console record type")
    return record_type


def _record_context(record_type: RecordType, obj: Model) -> dict[str, object]:
    return {
        **ConsoleEnvironment.context(),
        "record_type": record_type,
        "obj": obj,
        "record_title": record_type.title(obj),
        "record_subtitle": record_type.subtitle(obj),
        "record_url": record_type.url(obj),
        "record_parents": record_type.parents(obj),
    }


def _gate(operation: Operation | ToolOperation, owner: Owner | None) -> Gate | None:
    return operation.gate.resolve(owner) if operation.gate is not None else None


def _rendered_operation(
    request: HttpRequest, operation: Operation | ToolOperation, owner: Owner | None, url: str
) -> RenderedOperation:
    gate = _gate(operation, owner)
    return RenderedOperation(operation=operation, url=url, gate=gate, allowed=gate is None or gate.allows(request))


def record_detail(request: HttpRequest, record: str, pk: object) -> HttpResponse:
    record_type = _record_type(record)
    obj = get_object_or_404(record_type.queryset(), pk=pk)
    RecentRecords.remember(request, record_type, obj)
    panels: list[RenderedPanel] = []
    header_links: list[RecordLink] = []
    header_panel_keys: list[str] = []
    for panel in console.panels_for(record_type.key):
        facts = panel.facts(obj)
        operations = []
        in_header = False
        for operation in _offered_operations(panel, obj):
            url = _with_kept_query(
                reverse(
                    record_type.operation_url_name,
                    kwargs={"pk": obj.pk, "panel_key": panel.key, "operation_key": operation.key},
                ),
                request,
                (SUPPORT_TICKET_PARAM,),
            )
            if operation.header:
                header_links.append(RecordLink(label=operation.label, href=url))
                in_header = True
            else:
                operations.append(_rendered_operation(request, operation, panel.owner, url))
        if facts or operations or not in_header:
            panels.append(RenderedPanel(panel=panel, facts=facts, operations=operations))
        else:
            header_panel_keys.append(panel.key)
    response = render(
        request,
        "admin_console/record.html",
        {
            **_record_context(record_type, obj),
            "header_panel_keys": header_panel_keys,
            "record_links": [*header_links, *(_with_kept_ticket(link, request) for link in record_type.links(obj))],
            "related": RelatedRecords(record_type, obj).previews(),
            "attention": [
                AttentionItem(panel=rendered.panel, fact=fact)
                for rendered in panels
                for fact in rendered.facts
                if fact.tone in ATTENTION_TONES
            ],
            "regular_panels": [rendered for rendered in panels if not rendered.panel.danger],
            "danger_panels": [rendered for rendered in panels if rendered.panel.danger],
        },
    )
    if any(
        rendered.allowed and isinstance(rendered.operation, Operation) and rendered.operation.handoff is not None
        for panel in panels
        for rendered in panel.operations
    ):
        # Django's default "same-origin" cuts this page off from a tab it opens on another origin, so the
        # tool's ready message could never reach it. The looser policy applies only where a handoff is offered.
        response["Cross-Origin-Opener-Policy"] = HANDOFF_OPENER_POLICY
    return response


@require_safe
def record_list(request: HttpRequest, record: str) -> HttpResponse:
    """A record type's plural URL opens the tool that lists its records, or the lookup."""
    record_type = _record_type(record)
    if record_type.list_tool is None:
        return redirect(_with_query(reverse("admin_console_home"), request))
    return redirect(_with_query(reverse("admin_console_tool", kwargs={"tool_key": record_type.list_tool}), request))


@require_safe
def record_section(request: HttpRequest, record: str, pk: object, section: str) -> HttpResponse:
    """A record URL cut after its related lists or a panel leads back to the record, at that panel."""
    record_type = _record_type(record)
    obj = get_object_or_404(record_type.queryset(), pk=pk)
    # The query rides along, so a support ticket still fills in the reason on the record page.
    record_url = _with_query(record_type.url(obj), request)
    if section in (RELATED_SEGMENT, TOOLS_SEGMENT):
        return redirect(record_url)
    if console.get_panel(record_type.key, section) is None:
        raise Http404("Unknown console panel")
    return redirect(f"{record_url}#panel-{section}")


@require_safe
def results_index(request: HttpRequest) -> HttpResponse:
    """Each result shows once at its own URL, so the bare results URL leads to the lookup."""
    return redirect("admin_console_home")


@require_safe
def related_list(request: HttpRequest, record: str, pk: object, relation_key: str) -> HttpResponse:
    record_type = _record_type(record)
    obj = get_object_or_404(record_type.queryset(), pk=pk)
    relation = record_type.relation(relation_key)
    if relation is None:
        raise Http404("This record has no such related list")
    return render(
        request,
        "admin_console/related.html",
        {
            **_record_context(record_type, obj),
            "relation": relation,
            "page": RelatedRecords(record_type, obj).page(request, relation),
        },
    )


def _offered_operations(panel: Panel, obj: Model) -> list[Operation]:
    operations = panel.operations(obj)
    if panel.operation_keys is not None:
        undeclared = sorted({operation.key for operation in operations} - panel.operation_keys)
        if undeclared:
            raise ValueError(f"Console panel {panel.key!r} offers operations missing from operation_keys: {undeclared}")
    return operations


def _is_offered(panel: Panel, obj: Model, operation_key: str) -> bool:
    return any(operation.key == operation_key for operation in _offered_operations(panel, obj))


def _find_operation(panel: Panel, obj: Model, operation_key: str) -> Operation:
    # Look the operation up in what the panel offers now, so a stale form cannot run an operation the
    # current state no longer allows, for example suspending a team that is already suspended.
    for operation in _offered_operations(panel, obj):
        if operation.key == operation_key:
            return operation
    raise Http404("This operation is not available for this record right now")


def _require_gate(
    request: HttpRequest, operation: Operation | ToolOperation, owner: Owner | None, audit: structlog.BoundLogger
) -> None:
    # The page only disables the button. This check is the one that keeps a hand-built request out.
    gate = _gate(operation, owner)
    if gate is not None and not gate.allows(request):
        audit.warning("admin_console_operation_denied", method=request.method)
        raise PermissionDenied(f"Only {gate.label} can run {operation.label}")


# Query keys that name what a tool operation acts on, such as a record, a health check or an ingestion
# pipeline. Other values can hold customer data, for example a TopHog distinct ID that is an email
# address, so the audit log keeps only their key.
AUDITED_QUERY_KEYS = frozenset(
    {
        "check",
        "id",
        "organization",
        "organization_id",
        "pipelines",
        "project",
        "project_id",
        "schema",
        "source",
        "team",
        "team_id",
        "token",
        "user",
        "user_id",
    }
)


def _audit_query(request: HttpRequest) -> dict[str, str]:
    return {key: request.GET.get(key, "") if key in AUDITED_QUERY_KEYS else "<not logged>" for key in request.GET}


def _audited(audit: structlog.BoundLogger, run: Callable[[], R]) -> R:
    audit.info("admin_console_operation_started")
    try:
        result = run()
    except Exception:
        audit.exception("admin_console_operation_crashed")
        raise
    status = result.status_code if isinstance(result, HttpResponse) else None
    audit.info("admin_console_operation_finished", status=status, result_page=isinstance(result, Page))
    return result


def _operation_context(
    target: OperationTarget, operation: Operation | ToolOperation, form: forms.Form | None, request: HttpRequest
) -> dict[str, object]:
    return {
        **ConsoleEnvironment.context(),
        "target": target,
        "operation": operation,
        "form": form,
        # Templates call callables, so the preview handler cannot be tested there directly.
        "has_preview": getattr(operation, "preview", None) is not None,
        # Handlers that move money or send messages build an idempotency key from it, so a double submit runs once.
        "form_nonce": request.POST.get("form_nonce") or str(uuid.uuid4()),
    }


class ConfirmStep:
    """The form data an operation runs with: the submitted form, or the input a confirmed preview showed."""

    def __init__(self, request: HttpRequest, confirmation: ConfirmationToken) -> None:
        self.confirmation = confirmation
        self.token = request.POST.get("confirm_token") if request.method == "POST" else None
        self.data: QueryDict | None = None
        self.files: MultiValueDict | None = None
        if self.token is not None:
            confirmed = confirmation.load(self.token)
            if confirmed is not None:
                self.data, self.files = confirmed.data, confirmed.files
        elif request.method == "POST":
            self.data, self.files = request.POST, request.FILES

    @property
    def confirmed(self) -> bool:
        return self.token is not None

    @property
    def expired(self) -> bool:
        return self.confirmed and self.data is None

    def bind(self, operation: Operation | ToolOperation, initial: dict[str, object] | None = None) -> forms.Form | None:
        if operation.form_class is None:
            return None
        return operation.form_class(self.data, self.files, initial=initial or operation.form_initial)

    def render_expired(self, request: HttpRequest) -> HttpResponse:
        messages.error(request, "This confirmation expired or was made for something else. Review the change again.")
        return redirect(request.get_full_path())

    def render_preview(
        self, request: HttpRequest, context: dict[str, object], form: forms.Form, preview: Callable[[], Page]
    ) -> HttpResponse:
        page = preview().refuse_secrets("preview")
        if form.errors:
            return render(request, "admin_console/operation.html", context, status=400)
        return render(
            request,
            "admin_console/confirm.html",
            {**context, "page": page, "confirm_token": self.confirmation.sign(form)},
        )


def _no_store(response: HttpResponse) -> HttpResponse:
    add_never_cache_headers(response)
    return response


def _show_result(
    request: HttpRequest, operation: Operation | ToolOperation, target: OperationTarget, page: Page
) -> HttpResponse:
    result = OperationResult(
        actor_id=cast(User, request.user).pk, operation_label=operation.label, target=target, page=page
    )
    try:
        return _no_store(OperationResults.redirect_to(result))
    except Exception:
        # The operation already ran, and its result may hold a password that the control plane returns only
        # once. When the result cannot be stored, this response is the only way left to show it, so the page
        # renders here, at the cost that a reload would submit the form again.
        logger.exception("admin_console_result_handoff_failed", operation=operation.key)
        context = {**ConsoleEnvironment.context(), "result": result}
        return _no_store(render(request, "admin_console/result.html", context))


@require_GET
def operation_result(request: HttpRequest, result_id: str) -> HttpResponse:
    """The result page of an operation that ran. It shows once, so a reload never runs the operation again."""
    read = OperationResults.take(request, result_id)
    context = {**ConsoleEnvironment.context(), "result": read.result, "state": read.state}
    response = render(request, "admin_console/result.html", context, status=200 if read.result else 410)
    if read.state != ResultState.KEY_MISSING:
        OperationResults.forget_key(response, result_id)
    return _no_store(response)


def _preselected_choices(
    request: HttpRequest, form_class: type[forms.Form], field_type: type[forms.ChoiceField] = forms.ChoiceField
) -> dict[str, object]:
    # A link preselects choices, so an old URL that names one of several documents opens the form on it, and the
    # rows staff tick in a table open the form with those rows ticked.
    # Text fields stay empty: a reason taken from a URL would reach the audit log without staff writing it.
    return {
        name: request.GET.getlist(name) if isinstance(field, forms.MultipleChoiceField) else request.GET[name]
        for name, field in form_class.base_fields.items()
        if isinstance(field, field_type) and name in request.GET
    }


def _record_form_initial(request: HttpRequest, operation: Operation) -> dict[str, object] | None:
    # The one exception to empty text fields is an operation that opts in to a reason naming its support ticket.
    if operation.form_class is None:
        return None
    preselected = _preselected_choices(request, operation.form_class)
    ticket = request.GET.get(SUPPORT_TICKET_PARAM, "").strip()
    if operation.reason_from_ticket and ticket:
        preselected["reason"] = f"For ticket {ticket}"
    if not preselected:
        return operation.form_initial
    return {**(operation.form_initial or {}), **preselected}


def run_operation(request: HttpRequest, record: str, pk: object, panel_key: str, operation_key: str) -> HttpResponse:
    record_type = _record_type(record)
    obj = get_object_or_404(record_type.queryset(), pk=pk)
    panel = console.get_panel(record_type.key, panel_key)
    if panel is None:
        raise Http404("Unknown console panel")
    operation = _find_operation(panel, obj, operation_key)
    record_url = record_type.url(obj)

    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])
    audit = logger.bind(
        record=record_type.key,
        record_id=str(obj.pk),
        panel=panel.key,
        operation=operation.key,
        triggered_by=cast(User, request.user).email,
    )
    _require_gate(request, operation, panel.owner, audit)
    if request.method == "GET" and operation.form_class is None:
        return redirect(record_url)

    # The panel is part of the target, so a confirmation for one record or panel cannot confirm another.
    step = ConfirmStep(request, ConfirmationToken(request, f"{record_type.key}:{obj.pk}:{panel.key}", operation.key))
    if step.expired:
        return step.render_expired(request)
    form = step.bind(operation, initial=_record_form_initial(request, operation))
    title = record_type.title(obj)
    target = OperationTarget(
        kicker="This acts on",
        title=title,
        badge=f"{record_type.label} {obj.pk}",
        subtitle=record_type.subtitle(obj),
        back_url=record_url,
        breadcrumbs=(
            *record_type.parents(obj),
            RecordLink(label=title, href=record_url),
            RecordLink(label=panel.title, href=f"{record_url}#panel-{panel.key}"),
        ),
        is_record=True,
    )
    context = _operation_context(target, operation, form, request)
    if request.method == "GET":
        return render(request, "admin_console/operation.html", context)
    if form is not None and not form.is_valid():
        return render(request, "admin_console/operation.html", context, status=400)

    preview = operation.preview
    if preview is not None and form is not None and not step.confirmed:
        return step.render_preview(request, context, form, lambda: preview(request, obj, form))

    audit = audit.bind(reason=form.cleaned_data.get("reason") if form is not None else None)
    response = _audited(audit, lambda: operation.handler(request, obj, form))
    if not isinstance(response, HttpResponse) or response.status_code < 400:
        step.confirmation.discard_uploads()
    if response is None:
        return redirect(record_url)
    if isinstance(response, Page):
        return _show_result(request, operation, target, response)
    if response.status_code >= 400:
        obj.refresh_from_db()
        # A handler can fail after its state change committed, for example when a notification fails.
        # The operation is then no longer offered, and staff belong on the record page, not on a dead form.
        if form is not None and _is_offered(panel, obj, operation.key):
            return render(request, "admin_console/operation.html", context, status=response.status_code)
        if QueuedMessages.error_count(request) == 0:
            next_step = "Try again."
            if panel.owner is not None:
                next_step = f"Try again, or ask the {panel.owner.name} team if it keeps failing."
            messages.error(
                request,
                f"{operation.label} failed with status {response.status_code}. The page below shows the current "
                f"state. {next_step}",
            )
        return redirect(record_url)
    return response


def _get_tool(request: HttpRequest, tool_key: str, record: str | None) -> ConsoleTool:
    """The tool at this URL. Under a record's URL, only a tool about that record type, and only for a record that
    exists."""
    tool = console.get_tool(tool_key)
    if tool is None:
        raise Http404("Unknown console tool")
    if record is not None and (tool.subject != record or tool.subject_of(request) is None):
        raise Http404("Unknown console tool for this record")
    return tool


def _moves_under_record(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    """Redirects a tool URL that names its record in the query, such as ?team=7, to the same URL under that record.
    Staff keep bookmarks to these URLs, so they keep working. The redirect keeps the method and the body, so a form
    opened before the move still posts."""

    @functools.wraps(view)
    def redirect_or_view(request: HttpRequest, **kwargs: Any) -> HttpResponse:
        tool = console.get_tool(kwargs["tool_key"])
        if kwargs.get("record") is not None or tool is None or tool.subject is None:
            return view(request, **kwargs)
        obj = RECORD_TYPES[tool.subject].find(request.GET.get(tool.subject, ""))
        if obj is None:
            return view(request, **kwargs)
        query = request.GET.copy()
        del query[tool.subject]
        part = request.path.removeprefix(reverse("admin_console_tool", kwargs={"tool_key": tool.key}))
        return redirect(tool.url_for(obj) + part + (f"?{query.urlencode()}" if query else ""), preserve_request=True)

    return redirect_or_view


def _query_suffix(request: HttpRequest) -> str:
    query = request.META.get("QUERY_STRING", "")
    return f"?{query}" if query else ""


def _with_query(url: str, request: HttpRequest) -> str:
    # A tool can have sub-pages picked by query parameters, so its operations, live blocks and the way back keep them.
    return url + _query_suffix(request)


def _place_crumbs(
    tool: ConsoleTool, request: HttpRequest, tool_crumb: RecordLink | None = None
) -> tuple[RecordLink, ...]:
    """The breadcrumb through the record a tool page sits under. Empty for a page that sits under no record.

    `tool_crumb` closes a breadcrumb that has no steps. With steps, the last step already names the page.
    """
    place = tool.place(request)
    if place is None:
        return (tool_crumb,) if tool_crumb is not None else ()
    record_type = RECORD_TYPES[place.record_type]
    record = place.record
    steps = place.steps or ((tool_crumb,) if tool_crumb is not None else ())
    return (
        *record_type.parents(record),
        RecordLink(label=record_type.title(record), href=record_type.url(record)),
        *steps,
    )


@require_safe
@_moves_under_record
def tool_page(request: HttpRequest, tool_key: str, record: str | None = None, pk: object = None) -> HttpResponse:
    tool = _get_tool(request, tool_key, record)
    RecentTools.remember(request, tool)
    app_response = tool.app_page(request)
    if app_response is not None:
        return app_response
    offered = tool.operations(request)
    operations = [
        _rendered_operation(
            request,
            operation,
            tool.owner,
            _with_query(f"{tool.path(request)}{operation.key}/", request),
        )
        for operation in offered
        if operation.listed
    ]
    return render(
        request,
        "admin_console/tool.html",
        {
            **ConsoleEnvironment.context(),
            "tool": tool,
            "tool_path": tool.path(request),
            "place_crumbs": _place_crumbs(tool, request),
            "page": tool.page(request).refuse_secrets("tool page").check_operations(offered),
            "operations": operations,
            "query_suffix": _query_suffix(request),
        },
    )


@require_safe
@_moves_under_record
def tool_live(
    request: HttpRequest, tool_key: str, live_key: str, record: str | None = None, pk: object = None
) -> HttpResponse:
    """One live block of a tool page, for console.js to swap in. It reads only, like the page itself."""
    tool = _get_tool(request, tool_key, record)
    live = tool.live(request, live_key)
    if live is None:
        raise Http404("Unknown live block")
    tool_path = tool.path(request)
    live_url = _with_query(f"{tool_path}live/{live.key}/", request)
    response = render(
        request,
        "admin_console/_live.html",
        {"tool": tool, "tool_path": tool_path, "live": live, "live_url": live_url},
    )
    # console.js swaps in only a response that carries this header, never a login page or an error page.
    response["X-Console-Live"] = "1"
    response["Cache-Control"] = "no-store"
    return response


@require_safe
@_moves_under_record
def tool_download(
    request: HttpRequest, tool_key: str, download_key: str, record: str | None = None, pk: object = None
) -> HttpResponse:
    """A file a tool hands staff. It reads only, like the tool page that links to it."""
    tool = _get_tool(request, tool_key, record)
    download = tool.download(request, download_key)
    if download is None:
        raise Http404("Unknown download")
    response = HttpResponse(download.content, content_type=download.content_type)
    response["Content-Disposition"] = f'attachment; filename="{download.filename}"'
    response["Cache-Control"] = "no-store"
    return response


@_moves_under_record
def run_tool_operation(
    request: HttpRequest, tool_key: str, operation_key: str, record: str | None = None, pk: object = None
) -> HttpResponse:
    tool = _get_tool(request, tool_key, record)
    operation = next((op for op in tool.operations(request) if op.key == operation_key), None)
    if operation is None:
        raise Http404("This operation is not available right now")
    tool_url = _with_query(tool.path(request), request)

    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])
    # Under a record's URL the record comes from the path, so the audit log and the confirm token name it from there,
    # never from a query value that the tool ignores.
    subject = tool.subject_of(request)
    audit = logger.bind(
        tool=tool.key,
        operation=operation.key,
        record=tool.subject if subject is not None else None,
        record_id=str(subject.pk) if subject is not None else None,
        query=_audit_query(request),
        triggered_by=cast(User, request.user).email,
    )
    _require_gate(request, operation, tool.owner, audit)
    if request.method == "GET" and operation.form_class is None:
        return redirect(tool_url)

    target = OperationTarget(
        kicker="This runs from",
        title=tool.title,
        badge=tool.group,
        subtitle=tool.description,
        back_url=tool_url,
        breadcrumbs=_place_crumbs(tool, request, RecordLink(label=tool.title, href=tool_url)),
        is_record=False,
    )
    target_key = f"tool:{tool.key}:{tool.subject}:{subject.pk}" if subject is not None else f"tool:{tool.key}"
    step = ConfirmStep(request, ConfirmationToken(request, target_key, operation.key))
    if step.expired:
        return step.render_expired(request)

    # Only the rows ticked in a selectable table, which fill a multiple choice field. A link must not pick a single
    # choice such as an execution mode or a deactivation reason for staff.
    preselected = (
        _preselected_choices(request, operation.form_class, forms.MultipleChoiceField) if operation.form_class else {}
    )
    form = step.bind(operation, initial={**(operation.form_initial or {}), **preselected})
    context = _operation_context(target, operation, form, request)
    if request.method == "GET":
        return render(request, "admin_console/operation.html", context)
    if form is not None and not form.is_valid():
        return render(request, "admin_console/operation.html", context, status=400)

    preview = operation.preview
    if preview is not None and form is not None and not step.confirmed:
        return step.render_preview(request, context, form, lambda: preview(request, form))

    audit = audit.bind(reason=form.cleaned_data.get("reason") if form is not None else None)
    result = _audited(audit, lambda: operation.handler(request, form))
    if not isinstance(result, HttpResponse) or result.status_code < 400:
        step.confirmation.discard_uploads()
    if result is None:
        return redirect(tool_url)
    if isinstance(result, Page):
        return _show_result(request, operation, target, result)
    if result.status_code >= 400:
        if form is not None:
            return render(request, "admin_console/operation.html", context, status=result.status_code)
        if QueuedMessages.error_count(request) == 0:
            messages.error(request, f"{operation.label} failed with status {result.status_code}.")
        return redirect(tool_url)
    return result


def teams_moved(request: HttpRequest, rest: str) -> HttpResponse:
    """Team pages moved to /admin/console/projects/, the name staff see in the app. Staff keep bookmarks to console
    pages too, so an old link keeps working. The redirect keeps the method and the body, so an open form still posts."""
    query = request.META.get("QUERY_STRING", "")
    return redirect(f"/admin/console/projects/{rest}" + (f"?{query}" if query else ""), preserve_request=True)


def relation_moved(request: HttpRequest, record: str, pk: object, relation_key: str | None) -> HttpResponse:
    """A list of related records that a rename moved, such as the teams of an organization, which are its projects.
    Without a relation key the list is the record itself, such as the project of a team."""
    query = request.META.get("QUERY_STRING", "")
    record_type = _record_type(record)
    if relation_key is None:
        target = reverse(record_type.url_name, kwargs={"pk": pk})
    else:
        target = reverse(record_type.related_url_name, kwargs={"pk": pk, "relation_key": relation_key})
    return redirect(target + (f"?{query}" if query else ""), preserve_request=True)


def append_slash(request: HttpRequest, rest: str) -> HttpResponse:
    query = request.META.get("QUERY_STRING", "")
    return HttpResponseRedirect(f"/admin/console{rest}/" + (f"?{query}" if query else ""))
