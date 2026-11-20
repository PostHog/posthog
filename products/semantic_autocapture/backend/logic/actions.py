"""Turn named events into Action steps that match the event's signatures and no other known control."""

import re
from fnmatch import fnmatchcase
from itertools import combinations
from typing import Any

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
_QUERY_OR_FRAGMENT = r"/?(?:[?#].*)?$"
# Two roles share the phrase "a dialog"; the first listed, the plain dialog, is the one a step selects on.
_ROLE_OF_PHRASE: dict[str, str] = {}
for _role, _phrase in ANCESTOR_ROLES.items():
    _ROLE_OF_PHRASE.setdefault(_phrase, _role)
_EXTRAS = ("tag", "href", "label", "ancestor", "url")


def _quoted(value: str) -> str:
    # The backend selector parser matches quoted values literally, so only backslashes and quotes are escaped.
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _pattern(cleaned: str) -> str | None:
    """A regex for the raw values that path cleaning turned into `cleaned`, or None when it replaced a whole URL."""
    prefix, slash, _rest = cleaned.partition("/")
    if not slash or (prefix and not re.fullmatch(r"https?:", prefix)):
        return None
    pieces = []
    for segment in cleaned.split("/"):
        if segment == _ID_SEGMENT:
            pieces.append(r"[^/?#]+")
        elif _ALIAS_SEGMENT.match(segment):
            pieces.append(r"[^?#]+")
        elif "<" in segment:
            return None
        else:
            pieces.append(re.escape(segment))
    return "/".join(pieces)


def url_pattern(path: str) -> str | None:
    body = _pattern(path) if path.startswith("/") else None
    return rf"^https?://[^/?#]+{body}{_QUERY_OR_FRAGMENT}" if body is not None else None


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
    if identifier:
        identity: dict[str, str] = {"control": identifier}
        if signature.target_tag and not _on_control(signature, identifier):
            # The identifier names something the control sits in, such as a panel, which also holds other
            # controls, so the clicked element's tag stays part of the identity.
            identity["tag_name"] = signature.target_tag
    elif label:
        identity = label
    elif href:
        identity = {"href": href}
    elif ancestor:
        # Only the element the control sits in names it, and that element holds other controls too.
        identity = (
            {"ancestor": ancestor, "tag_name": signature.target_tag} if signature.target_tag else {"ancestor": ancestor}
        )
    else:
        return []
    extras: dict[str, dict[str, str] | None] = {
        # The clicked element's tag is a refinement, not part of the identity, because a redesign can swap it, such
        # as a textarea that becomes an input under the same identifier.
        "tag": {"tag_name": signature.target_tag} if signature.target_tag else None,
        "href": {"href": href} if href else None,
        "label": label,
        "ancestor": {"ancestor": ancestor} if ancestor else None,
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
            candidates.append(constraints)
    return candidates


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


def _selector_part_matches(part: str, signature: InteractionSignature) -> bool:
    parsed = re.fullmatch(r'\[([^=\]]+)="(.*)"\]', part)
    if parsed is None:
        return False
    attribute, value = parsed.group(1), parsed.group(2).replace('\\"', '"').replace("\\\\", "\\")
    if attribute == "role":
        return ANCESTOR_ROLES.get(value) == signature.ancestor or f'attr__role="{value}"' in signature.sample_chain
    # An Action selector matches the attribute on any element of the chain. The sample chain can be cut short, so
    # the signature's own fields also count, which errs towards a match and so towards caution.
    return f'attr__{attribute}="{value}"' in signature.sample_chain or value in (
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
        _selector_part_matches(part, signature) for part in re.findall(r'\[[^=\]]+="(?:[^"\\]|\\.)*"\]', step.selector)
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


def propose_action(
    label: ClusterLabel, signatures: list[InteractionSignature], data_attributes: list[str]
) -> ProposedAction:
    members = set(label.members)
    others = [signature for index, signature in enumerate(signatures) if index not in members]
    chosen: dict[tuple[str | None, ...], ProposedActionStep] = {}
    for_review: list[int] = []
    for index in label.members:
        signature = signatures[index]
        for constraints in _candidates(signature, data_attributes):
            step = _step(signature, constraints, [index])
            if not any(step_matches(step, other) for other in others):
                key = (step.event_type, step.tag_name, step.selector, step.text, step.href, step.url)
                previous = chosen.get(key)
                chosen[key] = _step(signature, constraints, [*(previous.members if previous else []), index])
                break
        else:
            for_review.append(index)
    return ProposedAction(name=label.name, steps=list(chosen.values()), for_review=for_review)


def propose_actions(
    labels: list[ClusterLabel], signatures: list[InteractionSignature], data_attributes: list[str]
) -> list[ProposedAction]:
    return [propose_action(label, signatures, data_attributes) for label in labels if label.name]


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
