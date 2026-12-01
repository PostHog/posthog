"""Enums of the "For you today" highlight source contract."""

from posthog.enums import LabeledStrEnum


class HighlightLabel(LabeledStrEnum):
    RISK = "risk", "Risk"
    OPPORTUNITY = "opportunity", "Opportunity"


class HighlightUnit(LabeledStrEnum):
    EVENTS = "events", "Events"
    PEOPLE = "people", "People"
    NUMBER = "number", "Number"


class HighlightMetricReason(LabeledStrEnum):
    ROUTINE = "routine", "You open this often"
    DASHBOARD = "dashboard", "On a dashboard you open often"
    KEY_METRIC = "key_metric", "Project key metric"
    POPULAR = "popular", "Opened often in this project"
    WATCHED = "watched", "You get updates on this"
    BUILT = "built", "You created or edited this"
    EXPERIMENT = "experiment", "An experiment you run"
    AGENT = "agent", "Your agents query this"
    EVALUATION = "evaluation", "An evaluation you created"


class HighlightInterval(LabeledStrEnum):
    DAY = "day", "Day"
    WEEK = "week", "Week"
    MONTH = "month", "Month"
