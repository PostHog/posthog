"""Defensive helpers for content destined for spreadsheet apps."""

import re
from typing import Any

# Characters that can trigger formula execution in spreadsheet applications
_FORMULA_TRIGGER_CHARS = ("=", "+", "-", "@", "\t", "\r")

# Python's csv writer leaves a field unquoted unless it holds a comma, a quote, CR or LF.
# Spreadsheet apps can still split such a field: Excel in locales with a decimal comma
# splits a .csv file on ";", and tab-separated pastes split on tabs. A trigger right
# after one of these separators then starts a new cell and runs as a formula.
_TRIGGER_AFTER_SEPARATOR = re.compile(r"([;\t])([=+\-@])")


def sanitize_formula_injection(value: Any) -> Any:
    """Prefix dangerous cell values with a single quote to prevent formula injection.

    Spreadsheet applications like Excel and Google Sheets interpret cells
    starting with =, +, -, @, tab, or carriage return as formulas. Prefixing
    with a single quote forces them to be treated as plain text. A =, +, - or @
    that follows a ";" or a tab inside the value gets the same prefix.
    """
    if not isinstance(value, str):
        return value
    value = _TRIGGER_AFTER_SEPARATOR.sub(r"\1'\2", value)
    if value and value[0] in _FORMULA_TRIGGER_CHARS:
        return f"'{value}"
    return value
