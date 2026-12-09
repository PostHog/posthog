"""Labels and annotations an alert's author sets on the rule, in the Prometheus sense.

Labels say who owns the alert and how urgent it is, such as `team` and `severity`, so a receiver can
route on them. Annotations carry context for the responder, such as `runbook_url`. Only annotations
take templates, because a label that changed with each check would make each check a new alert in
a receiver that keys on labels.
"""

from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Final
from urllib.parse import quote

import re2
import structlog

from posthog.dataclasses import frozen

from products.alerts_platform.backend.facade.grouping import UNSTORABLE, clipped_to, encoded_length
from products.alerts_platform.backend.logic import annotation_template

logger = structlog.get_logger(__name__)


MAX_RULE_LABELS: Final = 20
_MAX_RULE_ANNOTATIONS: Final = 20
_MAX_NAME_LENGTH: Final = 128
_MAX_LABEL_VALUE_BYTES: Final = 256
_MAX_ANNOTATION_VALUE_BYTES: Final = 4096

# Prometheus's own pattern, so a label survives a hop through Alertmanager unchanged.
_NAME_PATTERN: Final = r"[a-zA-Z_][a-zA-Z0-9_]*"
_NAME: Final = re2.compile(_NAME_PATTERN)
_RESERVED_PREFIX: Final = "posthog_"
_RESERVED_LABELS: Final = frozenset({"alertname"})

_LINK_SCHEME: Final = "https://"
_LINK_HOST: Final = re2.compile(r"[a-zA-Z0-9.-]+(:[0-9]+)?")
_LINK_HOST_END: Final = re2.compile(r"[/?#]")


class InvalidRuleMetadata(ValueError):
    pass


def validate_labels(labels: Mapping[str, str]) -> None:
    if len(labels) > MAX_RULE_LABELS:
        raise InvalidRuleMetadata(f"An alert can have at most {MAX_RULE_LABELS} labels.")
    for name, value in labels.items():
        _check_name(name, "label")
        if name in _RESERVED_LABELS:
            raise InvalidRuleMetadata(f"`{name}` is set by PostHog and cannot be a label.")
        _check_value(name, value, _MAX_LABEL_VALUE_BYTES)
        if "{{" in value:
            raise InvalidRuleMetadata(f"Label `{name}` cannot use a template. Only annotations can.")


def validate_annotations(annotations: Mapping[str, str], known_labels: Collection[str]) -> None:
    """`known_labels` are the names a template may reference: the grouping keys and the rule's labels."""
    if len(annotations) > _MAX_RULE_ANNOTATIONS:
        raise InvalidRuleMetadata(f"An alert can have at most {_MAX_RULE_ANNOTATIONS} annotations.")
    # One limit for the whole alert, so twenty annotations cannot each spend a full render's worth of work.
    work = annotation_template.RenderWork()
    for name, value in annotations.items():
        _check_name(name, "annotation")
        _check_value(name, value, _MAX_ANNOTATION_VALUE_BYTES)
        with _template_errors(name):
            template = annotation_template.parse(value)
            for reference in template.label_references():
                if reference not in known_labels:
                    raise InvalidRuleMetadata(
                        f"Annotation `{name}` uses `$labels.{reference}`, which is not a grouping key or a label of this alert."
                    )
            for pattern in template.literal_patterns():
                annotation_template.compile_pattern(pattern, work)
            if name.endswith("_url"):
                _render_host(name, _split_link(name, template).host, work)


def render_annotations(
    annotations: Mapping[str, str], *, labels: Mapping[str, str], value: float | None
) -> dict[str, str]:
    """Each annotation with its templates filled in from one group's labels and value.

    A label the group does not carry renders as nothing, as in Prometheus. An annotation that no
    longer validates, or whose template fails, is left out rather than sent with its template showing.

    A rendered annotation is held to the size a stored one may have. A template that repeats a long
    label can otherwise grow past what a provider accepts, and PagerDuty refuses the whole event. A
    cut link would open the wrong page, so a link that renders too long is left out instead.
    """
    rendered: dict[str, str] = {}
    # One limit for the whole notification. Once it runs out, the annotations after it are left out.
    work = annotation_template.RenderWork()
    for name, source in annotations.items():
        try:
            text = _render(name, source, labels, value, work)
            if UNSTORABLE.search(text):
                raise InvalidRuleMetadata(f"Annotation `{name}` renders a character that cannot be stored.")
            if name.endswith("_url") and encoded_length(text) > _MAX_ANNOTATION_VALUE_BYTES:
                raise InvalidRuleMetadata(f"Annotation `{name}` renders a link that is too long.")
            rendered[name] = clipped_to(text, _MAX_ANNOTATION_VALUE_BYTES)
        except InvalidRuleMetadata:
            logger.warning("alerts_platform.annotation_not_rendered", annotation=name)
    return rendered


def _render(
    name: str, source: str, labels: Mapping[str, str], value: float | None, work: annotation_template.RenderWork
) -> str:
    with _template_errors(name):
        template = annotation_template.parse(source)
        if not name.endswith("_url"):
            return _render_nodes(template.nodes, labels, value, work)
        link = _split_link(name, template)
        host = _render_host(name, link.host, work)
        # Quoting each printed value keeps a label from adding a path segment, a query or a fragment.
        path = _render_nodes(link.path, labels, value, work, escape_output=_quote_all)
    rendered = _LINK_SCHEME + host + path
    if _has_dot_segment(rendered):
        raise InvalidRuleMetadata(f"Annotation `{name}` renders a link that leaves its path.")
    return rendered


def _quote_all(text: str) -> str:
    return quote(text, safe="")


def _render_nodes(
    nodes: Sequence[annotation_template.Node],
    labels: Mapping[str, str],
    value: float | None,
    work: annotation_template.RenderWork,
    escape_output: Callable[[str], str] | None = None,
) -> str:
    data = annotation_template.LabelsData(labels=labels, value=value)
    return annotation_template.render(nodes, data=data, escape_output=escape_output, work=work)


@frozen
class _LinkParts:
    host: tuple[annotation_template.Node, ...]
    path: tuple[annotation_template.Node, ...]


def _split_link(name: str, template: annotation_template.Template) -> _LinkParts:
    """The nodes before the first `/`, `?` or `#` of the template's own text after `https://`, and the rest.

    A backslash stays in the host, where `_LINK_HOST` refuses it. Browsers and URL parsers disagree on whether
    it ends the host, so a link may not depend on either reading.
    """
    nodes = template.nodes
    first = nodes[0] if nodes else None
    if not isinstance(first, annotation_template.Text) or not first.text.startswith(_LINK_SCHEME):
        raise InvalidRuleMetadata(f"Annotation `{name}` must start with https://.")
    rest = (annotation_template.Text(text=first.text.removeprefix(_LINK_SCHEME)), *nodes[1:])
    for index, node in enumerate(rest):
        if not isinstance(node, annotation_template.Text):
            continue
        separator = _LINK_HOST_END.search(node.text)
        if separator is None:
            continue
        before, after = node.text[: separator.start()], node.text[separator.start() :]
        host = (*rest[:index], annotation_template.Text(text=before))
        return _LinkParts(host=host, path=(annotation_template.Text(text=after), *rest[index + 1 :]))
    return _LinkParts(host=rest, path=())


def _render_host(name: str, nodes: Sequence[annotation_template.Node], work: annotation_template.RenderWork) -> str:
    # A host that reads no label or value renders the same for every group, so ingested data never picks the site.
    if annotation_template.reads_data(nodes):
        raise InvalidRuleMetadata(
            f"Annotation `{name}` must name its host without a label or value, so a link always opens the same site."
        )
    host = _render_nodes(nodes, {}, None, work)
    if not _LINK_HOST.fullmatch(host):
        raise InvalidRuleMetadata(f"Annotation `{name}` must name a plain host after https://.")
    return host


def _has_dot_segment(url: str) -> bool:
    # Quoting stops a label value adding a segment, but a browser still resolves `..` and `%2e%2e`.
    # It also drops tabs and newlines and reads a backslash as a slash, so this check does too.
    path = re2.split(r"[?#]", re2.sub(r"[\t\n\r]", "", url), maxsplit=1)[0]
    return any(segment.lower().replace("%2e", ".") in (".", "..") for segment in re2.split(r"[/\\]", path)[3:])


@contextmanager
def _template_errors(name: str) -> Iterator[None]:
    try:
        yield
    except annotation_template.TemplateError as error:
        raise InvalidRuleMetadata(f"Annotation `{name}` has a template problem: {error}") from None


def _check_name(name: str, kind: str) -> None:
    # Before re2 and without the name, because neither re2 nor the JSON response can encode a lone surrogate.
    if UNSTORABLE.search(name):
        raise InvalidRuleMetadata(f"A {kind} name has a character that cannot be stored.")
    if len(name) > _MAX_NAME_LENGTH or not _NAME.fullmatch(name):
        raise InvalidRuleMetadata(
            f"`{name}` is not a valid {kind} name. Use letters, digits and underscores, "
            f"start with a letter or underscore, and use at most {_MAX_NAME_LENGTH} characters."
        )
    if name.startswith(_RESERVED_PREFIX):
        raise InvalidRuleMetadata(f"`{name}` uses the `{_RESERVED_PREFIX}` prefix, which PostHog reserves.")


def _check_value(name: str, value: str, max_bytes: int) -> None:
    if not value.strip():
        raise InvalidRuleMetadata(f"`{name}` needs a value.")
    if UNSTORABLE.search(value):
        raise InvalidRuleMetadata(f"The value of `{name}` has a character that cannot be stored.")
    if encoded_length(value) > max_bytes:
        raise InvalidRuleMetadata(f"The value of `{name}` is too long.")
