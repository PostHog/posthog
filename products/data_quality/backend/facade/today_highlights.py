"""Data quality's sources for the "For you today" list. Today finds this module by name."""

from products.highlights.backend.facade.contracts import HighlightSource

from ..today_highlights import SOURCE_NAME, find_failing_checks

HIGHLIGHT_SOURCES = (HighlightSource(name=SOURCE_NAME, find=find_failing_checks, scopes=("query:read",)),)
