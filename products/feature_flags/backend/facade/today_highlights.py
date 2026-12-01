"""Feature flags' sources for the "For you today" list. Today finds this module by name."""

from products.highlights.backend.facade.contracts import HighlightSource

from ..today_highlights import find_flag_highlights
from .today_seasonal import SEASONAL_FACTS as SEASONAL_FACTS

HIGHLIGHT_SOURCES = (HighlightSource(name="flags", find=find_flag_highlights, scopes=("feature_flag:read",)),)
