"""Sanitizer for customer-authored text rendered into trusted prompt preambles."""

import re

# \x0a (newline) is excluded so `keep_newlines` callers can preserve line structure.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")


def sanitize_prompt_text(text: str, max_len: int, *, keep_newlines: bool = False) -> str:
    # Backticks become apostrophes because the preamble fences these values as inline code.
    stripped = _CONTROL_CHARS_RE.sub(" ", text).replace("`", "'")
    if keep_newlines:
        lines = [" ".join(line.split()) for line in stripped.split("\n")]
        cleaned = "\n".join(line for line in lines if line)
    else:
        cleaned = " ".join(stripped.split())
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len] + "…"
    return cleaned
