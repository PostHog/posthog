"""Experiments' sources for the "For you today" list. Today finds this module by name."""

from products.highlights.backend.facade.contracts import HighlightSource

from ..today_highlights import find_experiment_highlights, find_experiment_number, name_experiment_numbers
from .today_seasonal import SEASONAL_FACTS as SEASONAL_FACTS

HIGHLIGHT_SOURCES = (
    HighlightSource(name="experiments", find=find_experiment_highlights, scopes=("experiment:read",)),
    HighlightSource(
        name="experiment_numbers",
        find=find_experiment_number,
        scopes=("experiment:read",),
        pulse_order=-1,
        number_names=name_experiment_numbers,
    ),
)
