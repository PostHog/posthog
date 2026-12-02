from collections.abc import Callable
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar, Protocol
from urllib.parse import urlsplit

from django import forms
from django.utils.safestring import SafeData

from posthog.dataclasses import frozen

if TYPE_CHECKING:
    from django.db.models import Model
    from django.http import HttpRequest, HttpResponse

    from posthog.admin.console.tools import Page


def is_internal_path(href: str) -> bool:
    # Browsers read a leading "/\\" like "//" and drop tabs and newlines anywhere, so "/\t/host" leaves the site too.
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in href):
        return False
    return href.startswith("/") and not href.startswith(("//", "/\\"))


class Tone(StrEnum):
    DEFAULT = "default"
    INFO = "info"
    SUCCESS = "success"
    WARNING = "warning"
    DESTRUCTIVE = "destructive"


@frozen
class Owner:
    name: str
    # Slug of a mini crest from @posthog/brand, for example "workflows". The build ships only the crests named here.
    crest: str
    # The Django group whose members may run this team's operations gated with Gate.owner().
    staff_group: str | None = None


# A card with more facts than this is a report. Put the detail in a tool and link to it.
MAX_FACTS_PER_PANEL = 8
# A plain fact value longer than this, or on more lines, shows its start and opens to the full value, so one long
# value such as a query does not push the rest of the page down.
COLLAPSE_FACT_CHARS = 160
COLLAPSE_FACT_LINES = 3


@frozen
class Fact:
    label: str
    value: str
    tone: Tone | None = None
    mono: bool = False
    # A console page the value links to, for example the team page of a team the fact names.
    href: str | None = None
    detail: str = ""

    def __post_init__(self) -> None:
        # The shell escapes facts. Markup from format_html or mark_safe would bypass the shared design.
        if any(isinstance(text, SafeData) for text in (self.label, self.value, self.detail)):
            raise ValueError(f"Fact {self.label!r} must be plain text, not markup")
        # Facts link within PostHog only, so a value that came from customer data cannot become an outside link.
        if self.href is not None and not is_internal_path(self.href):
            raise ValueError(f"Fact {self.label!r} links to {self.href!r}. Link to a PostHog path that starts with /.")

    @property
    def collapsed(self) -> bool:
        if self.href is not None or self.tone is not None:
            return False
        return len(self.value) > COLLAPSE_FACT_CHARS or self.value.count("\n") >= COLLAPSE_FACT_LINES

    @property
    def summary(self) -> str:
        first_line = self.value.split("\n", 1)[0]
        return f"{first_line[:COLLAPSE_FACT_CHARS].rstrip()}…"


def _unresolved_owner_gate(request: "HttpRequest") -> bool:
    # The shell resolves Gate.owner() against the panel or tool owner before it checks anything. Code that checks
    # the unresolved gate is a bug, and letting nobody through keeps that bug from opening the operation.
    return False


@frozen
class Gate:
    """Who may run an operation, on top of the staff check that every console page has.

    Use `Gate.owner()`, or a Django group or a reviewed rule for the rare case across projects. Not a Django model
    permission: `User.is_superuser` mirrors `is_staff` in PostHog, so every staff member has every permission and
    such a gate would let everyone in.
    """

    # Who passes, shown next to the disabled button so staff know whom to ask, for example
    # "members of the Billing Team group".
    label: str
    check: Callable[["HttpRequest"], bool]
    # Set by Gate.owner(). The shell replaces the gate with the staff group of the panel or tool owner.
    from_owner: bool = False

    @staticmethod
    def group(*names: str) -> "Gate":
        """Lets in the members of any one of the groups."""
        if not names:
            raise ValueError("Gate.group() needs at least one group name")
        listed = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} or {names[-1]}"
        return Gate(
            label=f"members of the {listed} group",
            check=lambda request: request.user.groups.filter(name__in=names).exists(),
        )

    @staticmethod
    def owner() -> "Gate":
        return Gate(label="members of the owning team's staff group", check=_unresolved_owner_gate, from_owner=True)

    def resolve(self, owner: Owner | None) -> "Gate":
        if not self.from_owner:
            return self
        if owner is None:
            raise ValueError("An operation uses Gate.owner(), but its panel or tool has no owner. Set an Owner.")
        if owner.staff_group is None:
            raise ValueError(
                f"An operation of {owner.name} uses Gate.owner(), but Owner {owner.name!r} has no staff_group. "
                "Set staff_group on the Owner to the Django group whose members may run it."
            )
        return Gate.group(owner.staff_group)

    def allows(self, request: "HttpRequest") -> bool:
        return self.check(request)


def check_danger(key: str, danger: bool, form_class: type[forms.Form] | None, undo_hint: str) -> None:
    # The console writes the reason to the audit log, so nobody runs a destructive action without saying why.
    if danger and (form_class is None or "reason" not in form_class.base_fields):
        raise ValueError(f"Danger operation {key!r} needs a form with a reason field")
    if danger and not undo_hint.strip():
        raise ValueError(
            f"Danger operation {key!r} needs an undo_hint that says how to undo it, or that it cannot be undone"
        )


HANDOFF_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1"})


@frozen
class Handoff:
    """Hands the file an operation returns to another tool, opened in a new tab, instead of downloading it.

    The console opens `url` when staff click, runs the operation in the background, and posts the file to that
    tab once it sends `{"type": "posthog-admin:ready"}`. The message is `{"type": "posthog-admin:handoff",
    "version": 1, "files": [{"name", "text"}]}`, and only the tab the console opened, at `url`'s origin, gets it.
    The file never goes through a server outside PostHog.

    The tool's tab keeps a handle that can navigate the admin tab until it lets go, so the tool must accept the
    message only from the PostHog origins it trusts, and set `window.opener = null` as soon as the file arrives.
    """

    url: str
    tool: str

    def __post_init__(self) -> None:
        parts = urlsplit(self.url)
        if not parts.netloc or not (
            parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in HANDOFF_LOCAL_HOSTS)
        ):
            raise ValueError(f"Handoff url {self.url!r} must be an https URL")
        if not self.tool.strip():
            raise ValueError("A handoff needs the tool's name")


class OperationHandler(Protocol):
    """Returns None when done. To report a failure, add an error message and return a 4xx or 5xx response.

    It may return a `Page` instead, which the console shows once as the result, for example a password that
    staff must copy now in a `Secret` block. An operation with a `Handoff` returns the file as an `HttpResponse`.
    """

    def __call__(
        self, request: "HttpRequest", obj: "Model", form: forms.Form | None
    ) -> "HttpResponse | Page | None": ...


class RecordPreviewHandler(Protocol):
    """Shows what an operation would change on the record before it runs, as a `Page`. It must not change anything.

    To refuse the input, add an error to the form; the console then shows the form again.
    """

    def __call__(self, request: "HttpRequest", obj: "Model", form: forms.Form) -> "Page": ...


@frozen
class Operation:
    """An action on a record. The handler returns None when it is done, and the console sends staff back to the record.

    An operation with a form gets its own form page. Without a form it runs from a button in the panel.
    """

    key: str
    label: str
    handler: OperationHandler
    danger: bool = False
    form_class: type[forms.Form] | None = None
    # Starting values for the form, usually the record's current state, so an unchanged submit changes nothing.
    form_initial: dict[str, object] | None = None
    description: str = ""
    undo_hint: str = ""
    gate: Gate | None = None
    # Staff confirm on a page that shows what will change, for an action that is hard to take back.
    preview: RecordPreviewHandler | None = None
    # The run button shows this until the next page loads, for an operation that takes a while.
    pending_label: str = ""
    # Opened from a support ticket link (`?ticket=<url>`), the reason starts as "For ticket <url>". Staff still read
    # and submit it, so only an operation whose reason names the ticket anyway opts in.
    reason_from_ticket: bool = False
    handoff: Handoff | None = None
    # The most used action on a record. The shell shows it once, as a button in the record header, not in its panel.
    header: bool = False

    def __post_init__(self) -> None:
        check_danger(self.key, self.danger, self.form_class, self.undo_hint)
        if self.handoff is not None and (self.form_class is not None or self.danger):
            raise ValueError(f"Operation {self.key!r} hands off a file, so it takes no form and cannot be a danger")
        if self.header and (self.gate is not None or self.danger or self.form_class is None):
            raise ValueError(
                f"Operation {self.key!r} sits in the header, a link to its form page. It needs a form, and the link "
                "shows neither who may run it nor that it is risky"
            )
        if self.preview is not None and self.form_class is None:
            raise ValueError(f"Operation {self.key!r} has a preview, so it needs a form for the preview to read")
        if self.reason_from_ticket and (self.form_class is None or "reason" not in self.form_class.base_fields):
            raise ValueError(f"Operation {self.key!r} fills its reason from the ticket, so it needs a reason field")


class ReasonForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), help_text="Goes into the audit log.")


class Panel:
    """One card on a record page. Subclass it in `<app>/console.py` and register it with `console.register_panel`.

    A panel returns data (facts and operations). The console renders it, so panels need no templates.
    Read posthog/admin/console/AGENTS.md before you add one.
    """

    record: ClassVar[str]
    key: ClassVar[str]
    title: ClassVar[str]
    # None when no team owns the data behind the panel. The console then shows no owner badge.
    owner: ClassVar[Owner | None]
    danger: ClassVar[bool] = False
    # A page sorts its panels by order, then by title. Core panels set an order below the default, so they lead.
    order: ClassVar[int] = 100
    # Every operation key that operations() can return, in any state. An old URL can point at an operation form only
    # on a panel that declares its keys, and the console refuses to show an operation whose key is not declared.
    operation_keys: ClassVar[frozenset[str] | None] = None

    def facts(self, obj: "Model") -> list[Fact]:
        return []

    def operations(self, obj: "Model") -> list[Operation]:
        return []
