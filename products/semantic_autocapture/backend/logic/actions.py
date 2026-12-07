"""Turn named events into Action steps that match the event's signatures and no other known control."""

import re
from dataclasses import replace
from fnmatch import fnmatchcase
from itertools import combinations
from typing import Any

from posthog.dataclasses import frozen

from ..facade.contracts import ClusterLabel, InteractionSignature, ProposedAction, ProposedActionStep
from .rendering import target_index
from .signatures import ANCESTOR_ROLES, LABEL_MAX_LENGTH

AUTOCAPTURE_EVENT = "$autocapture"
# Attributes a label or a container name can come from that a selector may match on. Ids are left out because many
# are generated per render or carry a record's id, so a step on one stops matching after a re-render or matches one
# record only.
NAME_ATTRIBUTES = ("aria-label", "title", "placeholder", "name")
# Path cleaning writes an id as ":id" and an alias as "<name>"; an alias can stand for more than one raw segment.
_ID_SEGMENT = ":id"
_ALIAS_SEGMENT = re.compile(r"^<[^/<>]+>$")
# Path cleaning leaves a record's id in place when no rule matches it. A number, a UUID or other hex string, or 8 or
# more letters and digits with a digit among them, such as an insight's short id, is an id. A word with a digit, such
# as "google-oauth2", has a hyphen and letters that are not hex, so it stays literal.
_NUMBERED_ID_SEGMENT = re.compile(r"\d+|(?=.*\d)(?:[0-9a-fA-F-]{8,}|[A-Za-z0-9]{8,})")
# A short id without a digit, such as a playlist's "PWCjZxer", mixes upper and lower case at random. A camelCase word,
# such as the tab name "sessionRecordings", also mixes case, but each of its capitals starts a lowercase run.
_LETTER_ID_SEGMENT = re.compile(r"(?=.*[a-z])(?=.*[A-Z])[A-Za-z]{8,}")
_CAMEL_CASE_WORD = re.compile(r"[A-Za-z][a-z]+(?:[A-Z][a-z]+)*")
_QUERY_OR_FRAGMENT = r"/?(?:[?#].*)?$"
# Two roles share the phrase "a dialog"; the first listed, the plain dialog, is the one a step selects on.
_ROLE_OF_PHRASE: dict[str, str] = {}
for _role, _phrase in ANCESTOR_ROLES.items():
    _ROLE_OF_PHRASE.setdefault(_phrase, _role)
_EXTRAS = ("tag", "href", "label", "ancestor", "url")
_SELECTOR_PART = re.compile(r'\[[^=\]]+="(?:[^"\\]|\\.)*"\]')
_CHAIN_VALUE = re.compile(r'="((?:[^"\\]|\\.)*)"')


def _quoted(value: str) -> str:
    # The backend selector parser matches quoted values literally, so only backslashes and quotes are escaped.
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _is_record_id(segment: str) -> bool:
    if _NUMBERED_ID_SEGMENT.fullmatch(segment):
        return True
    return bool(_LETTER_ID_SEGMENT.fullmatch(segment)) and not _CAMEL_CASE_WORD.fullmatch(segment)


def _segments_pattern(segments: list[str]) -> str | None:
    pieces = []
    for segment in segments:
        # A step pinned to one record's page or link stops counting the same control on every other record.
        if segment == _ID_SEGMENT or _is_record_id(segment):
            pieces.append(r"[^/?#]+")
        elif _ALIAS_SEGMENT.match(segment):
            pieces.append(r"[^?#]+")
        elif "<" in segment:
            return None
        else:
            pieces.append(re.escape(segment))
    return "/".join(pieces)


def _pattern(cleaned: str) -> str | None:
    """A regex for the raw values that path cleaning turned into `cleaned`, or None when it replaced a whole URL."""
    prefix, slash, _rest = cleaned.partition("/")
    if not slash or (prefix and not re.fullmatch(r"https?:", prefix)):
        return None
    return _segments_pattern(cleaned.split("/"))


def url_pattern(*paths: str) -> str | None:
    """A regex for the raw URLs of any of the pages, or None when path cleaning replaced a whole URL."""
    if not paths or not all(path.startswith("/") for path in paths):
        return None
    split = [path.split("/") for path in paths]
    shared = 1
    while all(len(segments) > shared + 1 for segments in split) and len({tuple(s[: shared + 1]) for s in split}) == 1:
        shared += 1
    head = _segments_pattern(split[0][:shared])
    tails: set[str] = set()
    for segments in split:
        tail = _segments_pattern(segments[shared:])
        if head is None or tail is None:
            return None
        tails.add(tail)
    alternatives = "|".join(sorted(tails))
    body = f"{head}/{alternatives if len(tails) == 1 else f'(?:{alternatives})'}"
    return rf"^https?://[^/?#]+{body}{_QUERY_OR_FRAGMENT}"


def href_pattern(href: str) -> str | None:
    body = _pattern(href)
    return rf"^{body}{_QUERY_OR_FRAGMENT}" if body is not None else None


def _attribute_selector(chain: str, value: str, names: tuple[str, ...] | list[str]) -> str | None:
    """A selector for the attribute that carries `value` in the chain, limited to the given attribute names."""
    for name in re.findall(rf'attr__([a-zA-Z0-9_:.\-]+)="{re.escape(value)}"', chain):
        if any(fnmatchcase(name, entry) for entry in names):
            return f'[{name}="{_quoted(value)}"]'
    return None


def _on_control(signature: InteractionSignature, selector: str) -> bool:
    """Whether the selector's attribute sits on the clicked element or inside it, not on an element above it."""
    segments = signature.sample_chain.split(";")
    attribute = selector.strip("[]").replace('\\"', '"')
    return any(
        f"attr__{attribute}" in segment for segment in segments[: target_index(segments, signature.target_tag) + 1]
    )


def _label_constraint(signature: InteractionSignature) -> dict[str, str] | None:
    """How a step can match the control's label: its text or the attribute it came from, or None when it cannot."""
    label = signature.label
    # A value label changes with state, and a label at the length cap was cut, so neither matches exactly.
    if not label or signature.label_is_value or len(label) >= LABEL_MAX_LENGTH:
        return None
    if f'text="{label}"' in signature.sample_chain:
        return {"text": label}
    selector = _attribute_selector(signature.sample_chain, label, NAME_ATTRIBUTES)
    if selector:
        return {"control": selector}
    if f'attr__id="{label}"' in signature.sample_chain:
        return None
    # The extractor reads the first text in the chain, which can sit above the control's own elements.
    return {"text": label}


def _ancestor_selector(signature: InteractionSignature, data_attributes: list[str]) -> str | None:
    if not signature.ancestor:
        return None
    role = _ROLE_OF_PHRASE.get(signature.ancestor)
    if role:
        return f'[role="{role}"]'
    return _attribute_selector(signature.sample_chain, signature.ancestor, [*data_attributes, "aria-label"])


def _anchored(constraints: dict[str, str], identifier_on_control: bool) -> bool:
    """Whether the set pins one control across the whole app, not only among the known signatures.

    The exactness check sees only the most clicked signatures, so a set that is exact there can still match many
    controls in the long tail. An identifier on the control, a link target or a page pins the control. A label such as
    "Cancel" names many controls and a container such as a side panel holds many, so neither pins one alone. A label
    inside a named container pins one, but a role such as a dialog names no container in particular.
    """
    if identifier_on_control or "url" in constraints or "href" in constraints:
        return True
    container = constraints.get("ancestor")
    named_container = container is not None and not container.startswith("[role=")
    return named_container and ("text" in constraints or "control" in constraints)


def _candidates(signature: InteractionSignature, data_attributes: list[str]) -> list[dict[str, str]]:
    """Constraint sets for one signature, least specific first. Empty when nothing stable identifies the control."""
    identifier = (
        _attribute_selector(signature.sample_chain, signature.data_attr, data_attributes)
        if signature.data_attr
        else None
    )
    href = href_pattern(signature.href) if signature.href else None
    url = url_pattern(signature.path)
    label = _label_constraint(signature)
    ancestor = _ancestor_selector(signature, data_attributes)
    identifier_on_control = identifier is not None and _on_control(signature, identifier)
    container = ancestor
    if identifier and not identifier_on_control:
        # The identifier names something the control sits in, such as a panel, which also holds other controls. It
        # takes the place of the container, so the clicked element's tag stays part of the identity and a label
        # attribute can still name the control inside it.
        container = identifier
    identity = _identity(signature, identifier if identifier_on_control else None, label, href, container)
    if identity is None:
        return []
    extras: dict[str, dict[str, str] | None] = {
        # The clicked element's tag is a refinement, not part of the identity, because a redesign can swap it, such
        # as a textarea that becomes an input under the same identifier.
        "tag": {"tag_name": signature.target_tag} if signature.target_tag else None,
        "href": {"href": href} if href else None,
        "label": label,
        "ancestor": {"ancestor": container} if container else None,
        "url": {"url": url} if url else None,
    }
    # Fewer constraints first, and a page constraint only after every set without one, because a step without a
    # page keeps matching when the control moves to another page.
    refinements = sorted(
        (subset for size in range(len(_EXTRAS) + 1) for subset in combinations(_EXTRAS, size)),
        key=lambda subset: ("url" in subset, len(subset)),
    )
    candidates = []
    for refinement in refinements:
        constraints = dict(identity)
        for name in refinement:
            extra = extras[name]
            # A missing constraint, or one the identity already holds, makes this set the same as a smaller one.
            if extra is None or any(key in constraints for key in extra):
                break
            constraints.update(extra)
        else:
            if _anchored(constraints, identifier_on_control):
                candidates.append(constraints)
    return candidates


def _identity(
    signature: InteractionSignature,
    control: str | None,
    label: dict[str, str] | None,
    href: str | None,
    container: str | None,
) -> dict[str, str] | None:
    """The constraints that pick out the control itself, from the most to the least direct evidence, or None when
    nothing does. `control` is an identifier on the clicked element, not on something it sits in."""
    if control:
        return {"control": control}
    if label:
        return label
    if href:
        return {"href": href}
    if container:
        # Only the element the control sits in names it, and that element holds other controls too.
        return (
            {"ancestor": container, "tag_name": signature.target_tag}
            if signature.target_tag
            else {"ancestor": container}
        )
    if signature.event_type == "submit":
        # A form rarely has an identifier, a text or a link, but a page seldom has more than one form to submit.
        return {"tag_name": signature.target_tag} if signature.target_tag else {}
    return None


def _step(signature: InteractionSignature, constraints: dict[str, str], members: list[int]) -> ProposedActionStep:
    # The container comes first because a space in a selector means "inside", read from the outermost element.
    parts = [constraints[key] for key in ("ancestor", "control") if key in constraints]
    return ProposedActionStep(
        event_type=signature.event_type,
        tag_name=constraints.get("tag_name"),
        selector=" ".join(parts) or None,
        text=constraints.get("text"),
        href=constraints.get("href"),
        href_matching="regex" if "href" in constraints else None,
        url=constraints.get("url"),
        url_matching="regex" if "url" in constraints else None,
        members=members,
    )


@frozen
class _SelectorPart:
    """One `[attribute="value"]` part of a selector, with the value unescaped."""

    attribute: str
    value: str


def _selector_part(part: str) -> _SelectorPart | None:
    parsed = re.fullmatch(r'\[([^=\]]+)="(.*)"\]', part)
    if parsed is None:
        return None
    return _SelectorPart(attribute=parsed.group(1), value=parsed.group(2).replace('\\"', '"').replace("\\\\", "\\"))


def _selector_part_matches(part: str, signature: InteractionSignature) -> bool:
    parsed = _selector_part(part)
    if parsed is None:
        return False
    if parsed.attribute == "role":
        return (
            ANCESTOR_ROLES.get(parsed.value) == signature.ancestor
            or f'attr__role="{parsed.value}"' in signature.sample_chain
        )
    # An Action selector matches the attribute on any element of the chain. The sample chain can be cut short, so
    # the signature's own fields also count, which errs towards a match and so towards caution.
    return f'attr__{parsed.attribute}="{parsed.value}"' in signature.sample_chain or parsed.value in (
        signature.data_attr,
        signature.label,
        signature.ancestor,
    )


def step_matches(step: ProposedActionStep, signature: InteractionSignature) -> bool:
    """Whether the step matches a signature, read the way a compiled step reads the chain.

    A compiled step matches a tag or a text on any element of the chain, not only on the clicked control. Almost
    every chain holds a div, so a step on a div's text also matches a link inside a div with that text.
    """
    if step.event_type != signature.event_type:
        return False
    if (
        step.tag_name is not None
        and step.tag_name != signature.target_tag
        and not re.search(rf"(^|;){re.escape(step.tag_name)}(\.|$|;|:)", signature.sample_chain)
    ):
        return False
    if step.selector is not None and not all(
        _selector_part_matches(part, signature) for part in _SELECTOR_PART.findall(step.selector)
    ):
        return False
    if step.text is not None and signature.label != step.text:
        chain_text = step.text.replace('"', '\\"')
        if f'text="{chain_text}"' not in signature.sample_chain:
            return False
    if step.href is not None and not re.search(step.href, signature.href or ""):
        return False
    if step.url is not None and not re.search(step.url, f"https://app.example.com{signature.path}"):
        return False
    return True


class SignatureIndex:
    """Signatures by event type and by every value they carry, so a step is checked only against the signatures
    that could match it. Checking every step against every signature grows with the square of the signature count."""

    def __init__(self, signatures: list[InteractionSignature]) -> None:
        self.signatures = signatures
        self._by_event: dict[str, list[int]] = {}
        self._linked: dict[str, list[int]] = {}
        self._by_value: dict[tuple[str, str], set[int]] = {}
        for index, signature in enumerate(signatures):
            event = signature.event_type
            self._by_event.setdefault(event, []).append(index)
            if signature.href:
                self._linked.setdefault(event, []).append(index)
            values = {*_CHAIN_VALUE.findall(signature.sample_chain), signature.data_attr, signature.label}
            values.add(signature.ancestor)
            for value in values - {""}:
                self._by_value.setdefault((event, value), set()).add(index)

    def matching(self, step: ProposedActionStep) -> list[int]:
        """The signatures the step matches, in order."""
        return [index for index in self._shortlist(step) if step_matches(step, self.signatures[index])]

    def matches_other(self, step: ProposedActionStep, members: set[int]) -> bool:
        return any(
            index not in members and step_matches(step, self.signatures[index]) for index in self._shortlist(step)
        )

    def _shortlist(self, step: ProposedActionStep) -> list[int]:
        """Every signature the step can match, and usually few others."""
        found: set[int] | None = None
        for values in _required_values(step):
            holders = set().union(*(self._by_value.get((step.event_type, value), set()) for value in values))
            found = holders if found is None else found & holders
        if found is not None:
            return sorted(found)
        return (self._linked if step.href is not None else self._by_event).get(step.event_type, [])


def _required_values(step: ProposedActionStep) -> list[set[str]]:
    """For each selector part and text of the step, the values one of which a signature must carry to match it.

    A selector value that holds a quote, or any value that holds a backslash, can be written in a chain in more than
    one way, so it is left out and does not narrow the signatures.
    """
    required = []
    for part in _SELECTOR_PART.findall(step.selector or ""):
        parsed = _selector_part(part)
        if parsed is None or not parsed.value or '"' in parsed.value or "\\" in parsed.value:
            continue
        phrase = ANCESTOR_ROLES.get(parsed.value) if parsed.attribute == "role" else None
        required.append({parsed.value, phrase} if phrase else {parsed.value})
    if step.text and "\\" not in step.text:
        required.append({step.text, step.text.replace('"', '\\"')})
    return required


def propose_action(
    label: ClusterLabel,
    signatures: list[InteractionSignature],
    data_attributes: list[str],
    index: SignatureIndex | None = None,
) -> ProposedAction:
    """Steps that match the event's signatures and no other. Pass an index of the same signatures when proposing
    several actions, so it is built once."""
    known = index if index is not None else SignatureIndex(signatures)
    members = set(label.members)
    chosen: dict[tuple[str | None, ...], ProposedActionStep] = {}
    for_review: list[int] = []
    for member in label.members:
        signature = signatures[member]
        for constraints in _candidates(signature, data_attributes):
            step = _step(signature, constraints, [member])
            if not known.matches_other(step, members):
                key = (step.event_type, step.tag_name, step.selector, step.text, step.href, step.url)
                previous = chosen.get(key)
                chosen[key] = _step(signature, constraints, [*(previous.members if previous else []), member])
                break
        else:
            for_review.append(member)
    # Steps that differ only in their page become one step on any of those pages. It matches exactly what the separate
    # steps match, so it stays exact, and a reviewer reads one step instead of one per page.
    by_page: dict[tuple[str | bool | None, ...], list[ProposedActionStep]] = {}
    for step in chosen.values():
        page_key = (step.event_type, step.tag_name, step.selector, step.text, step.href, step.url is not None)
        by_page.setdefault(page_key, []).append(step)
    steps = [
        group[0]
        if len(group) == 1
        else replace(
            group[0],
            url=url_pattern(*(signatures[member].path for step in group for member in step.members)),
            members=sorted(member for step in group for member in step.members),
        )
        for group in by_page.values()
    ]
    return ProposedAction(name=label.name, steps=steps, for_review=for_review)


def propose_actions(
    labels: list[ClusterLabel], signatures: list[InteractionSignature], data_attributes: list[str]
) -> list[ProposedAction]:
    index = SignatureIndex(signatures)
    return [propose_action(label, signatures, data_attributes, index) for label in labels if label.name]


def action_step_fields(step: ProposedActionStep) -> dict[str, Any]:
    """The step in the field names of an Action step, so it can be compiled or saved as one."""
    return {
        "event": AUTOCAPTURE_EVENT,
        "tag_name": step.tag_name,
        "selector": step.selector,
        "text": step.text,
        "text_matching": "exact" if step.text is not None else None,
        "href": step.href,
        "href_matching": step.href_matching,
        "url": step.url,
        "url_matching": step.url_matching,
        "properties": [{"key": "$event_type", "value": step.event_type, "operator": "exact", "type": "event"}],
    }
