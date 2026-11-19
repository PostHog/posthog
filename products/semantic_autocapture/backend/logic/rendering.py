"""
One sentence per interaction signature, for the embedding model and for a reviewer reading a dump.

The sentence carries the verb, the kind of element, its label, the data attribute, what it sits in, the
link target and the page, in that order, so two signatures of the same action read alike even when their chains differ.
"""

from __future__ import annotations

import re

from ..facade.contracts import InteractionSignature

VERBS = {
    "click": "Click",
    "change": "Change",
    "submit": "Submit",
    "touch": "Touch",
    "value_changed": "Change value in",
    "toggle": "Toggle",
    "menu_action": "Press menu",
    "swipe": "Swipe",
    "pinch": "Pinch",
    "pan": "Pan",
    "rotation": "Rotate",
    "long_press": "Long press",
    "scroll": "Scroll in",
}
TAG_NOUNS = {
    "a": "link",
    "img": "image",
    "input": "input",
    "select": "dropdown",
    "textarea": "text area",
    "td": "table cell",
    "th": "table header",
    "tr": "table row",
    "li": "list item",
    "svg": "icon",
    "path": "icon",
}
# Layout and component-library classes say nothing about what an element does, so they never become a label.
# The last group is the wrapper parts a button component renders around its icon and text.
GENERIC_CLASS_PATTERN = re.compile(
    r"^(?:Lemon[A-Z]|button-primitive|ph-|group/|[a-z]+:|[!@\[]|\d|"
    r"(?:flex|grid|gap|p|px|py|pt|pb|pl|pr|m|mx|my|mt|mb|ml|mr|w|h|min|max|text|font|bg|border|rounded|shrink|grow|"
    r"items|justify|self|space|overflow|relative|absolute|fixed|sticky|z|opacity|cursor|select|truncate|whitespace|"
    r"leading|tracking|inline|block|hidden|size|col|row|order|transition|duration|ease|shadow|outline|ring|"
    r"content|place|align|object|visible|invisible|sr|not|isolate|container|chrome|icon|wrapper|inner|"
    r"active|selected|disabled|checked|open|closed|expanded|collapsed|loading|undefined|null|true|false)(?:-|$))"
)
MAX_LABEL_CLASSES = 3
# `LemonTabs__tab-content` says nothing in its component half and "tab content" in its element half.
_COMPONENT_ELEMENT = re.compile(r"^Lemon[A-Z][A-Za-z]*__(.+)$")
_WORD_BOUNDARY = re.compile(r"__|--|[-_]|(?<=[a-z0-9])(?=[A-Z])")


def _target_index(segments: list[str], target_tag: str) -> int:
    return next(
        (
            index
            for index, candidate in enumerate(segments)
            if re.match(rf"{re.escape(target_tag)}(?:[.:]|$)", candidate)
        ),
        0,
    )


def _target_segment(sample_chain: str, target_tag: str) -> str:
    segments = sample_chain.split(";")
    return segments[_target_index(segments, target_tag)] if segments else ""


def _segment_classes(segment: str) -> list[str]:
    return [cls for cls in segment.split(":", 1)[0].split(".")[1:] if cls]


def control_classes(sample_chain: str, target_tag: str) -> list[list[str]]:
    """The classes of the clicked element first, then of each element above it up to the click target."""
    segments = sample_chain.split(";")
    return [_segment_classes(segment) for segment in segments[: _target_index(segments, target_tag) + 1]]


def target_attribute(sample_chain: str, target_tag: str, name: str) -> str:
    match = re.search(rf'attr__{re.escape(name)}="([^"]*)"', _target_segment(sample_chain, target_tag))
    return match.group(1) if match else ""


def _is_generic(cls: str) -> bool:
    # A variant, arbitrary value or group marker (`hover:`, `data-[state=open]:`, `group/person`) is a utility class.
    return bool(GENERIC_CLASS_PATTERN.match(cls)) or any(char in cls for char in ":[]/")


def class_label(classes: list[str], tag: str) -> str:
    """Words from the first few classes that name the element rather than style it, each word once."""
    named = [_COMPONENT_ELEMENT.sub(r"\1", cls) for cls in classes]
    meaningful = [cls for cls in named if not _is_generic(cls)][:MAX_LABEL_CLASSES]
    words = [word for cls in meaningful for word in _WORD_BOUNDARY.split(cls) if word and word.lower() != tag]
    first_spelling: dict[str, str] = {}
    for word in words:
        first_spelling.setdefault(word.lower(), word)
    return " ".join(first_spelling.values())


def styled_label(sample_chain: str, target_tag: str) -> str:
    """Class words of the clicked element, which say which icon or part it is, else of an element above it up to the control."""
    for classes in control_classes(sample_chain, target_tag):
        label = class_label(classes, target_tag)
        if label:
            return label
    return ""


def render_signature(signature: InteractionSignature) -> str:
    verb = VERBS.get(signature.event_type, "Interact with")
    noun = TAG_NOUNS.get(signature.target_tag, signature.target_tag or "element")
    if signature.target_tag == "input":
        input_type = target_attribute(signature.sample_chain, "input", "type")
        noun = f"{input_type} input" if input_type else noun
    parts = [verb, noun]
    if signature.label:
        if signature.label_is_value:
            parts.append(f'with a changing label such as "{signature.label}"')
        else:
            parts.append(f'labeled "{signature.label}"')
    else:
        styled = styled_label(signature.sample_chain, signature.target_tag)
        if styled:
            parts.append(f"styled as {styled}")
    if signature.data_attr:
        parts.append(f"identified as {signature.data_attr}")
    if signature.ancestor:
        parts.append(f"inside {signature.ancestor}")
    if signature.href:
        parts.append(f"linking to {signature.href}")
    parts.append(f"on page {signature.path}" if signature.path else "on an unknown page")
    return " ".join(parts)
