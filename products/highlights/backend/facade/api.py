"""Helpers for "For you today" highlight sources: number and text formatting, and product use."""

from ..logic import formatting
from .contracts import HighlightContext


def human(value: float) -> str:
    return formatting.human(value)


def exact(value: float, decimal_places: int | None = None) -> str:
    return formatting.exact(value, decimal_places)


def users(count: float) -> str:
    return formatting.users(count)


def short(text: str, limit: int = 60) -> str:
    return formatting.short(text, limit)


def uses_product(context: HighlightContext, *product_paths: str) -> bool:
    return formatting.uses_product(context, *product_paths)
