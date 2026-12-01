"""Exported enums for today. Every enum used in a contract dataclass field lives here."""

from posthog.enums import LabeledStrEnum


class KeyClauseRole(LabeledStrEnum):
    PROBLEM = "problem", "Problem"
    CAUSE = "cause", "Cause"
    FIX = "fix", "Fix"


class CitedSource(LabeledStrEnum):
    CODE = "code", "Code"
    SLACK = "slack", "Slack"


class FigureText(LabeledStrEnum):
    LEAD = "lead", "Lead"
    IMPACT = "impact", "Impact"


class ImpactNumberKey(LabeledStrEnum):
    TICKETS = "tickets", "Support tickets"
    QUERY_HOURS = "query-hours", "Database hours"


class FigureSourceKind(LabeledStrEnum):
    SIGNAL = "signal", "Signal"
    RESEARCH = "research", "Agent's research"


class HighlightsStatus(LabeledStrEnum):
    COMPUTING = "computing", "Computing"
    READY = "ready", "Ready"
    FAILED = "failed", "Failed"


class HighlightPriority(LabeledStrEnum):
    P1 = "P1", "P1"
    P2 = "P2", "P2"
    P3 = "P3", "P3"
    P4 = "P4", "P4"


class HighlightPinStatus(LabeledStrEnum):
    READY = "ready", "Ready"
    UNAVAILABLE = "unavailable", "Unavailable"


class PulseSlotStatus(LabeledStrEnum):
    PENDING = "pending", "Loading"
    READY = "ready", "Ready"
    EMPTY = "empty", "No data"
    ERROR = "error", "Could not load"


class SeasonalActionKind(LabeledStrEnum):
    ASK_AI = "ask_ai", "Do it with PostHog AI"
    OPEN_PAGE = "open_page", "Open a page in PostHog"
    OPEN_URL = "open_url", "Open a PostHog guide in a new tab"


class SeasonalItemRule(LabeledStrEnum):
    ALWAYS = "always", "Everyone"
    ERROR_ALERTS = "error_alerts", "Uses error tracking; done when new issues alert"
    METRIC_ALERT = "metric_alert", "Has a key trends insight; done when one of them has an alert"
    SCOUT = "scout", "Can set up the Inbox with AI on; done when the Inbox is watching"
    ROLLING_OUT_FLAGS = "rolling_out_flags", "Created a flag that is only partly rolled out; the person ticks it"
    RUNNING_EXPERIMENTS = "running_experiments", "Has a running experiment of their own"
    CHAT_CONNECTOR = "chat_connector", "Everyone; done when the Claude app is connected"


class SeasonalItemIcon(LabeledStrEnum):
    BELL = "bell", "Bell"
    BUG = "bug", "Bug"
    CHECK = "check", "Check"
    FLAG = "flag", "Flag"
    GRAPH = "graph", "Graph"
    LAPTOP = "laptop", "Laptop"
    MESSAGE = "message", "Message"
    NOTIFICATION = "notification", "Notification"
    PLUG = "plug", "Plug"
    PULSE = "pulse", "Pulse"
    ROCKET = "rocket", "Rocket"
    SERVER = "server", "Server"
    SPARKLES = "sparkles", "Sparkles"
    TOGGLE = "toggle", "Toggle"
    WARNING = "warning", "Warning"


class HogAccessory(LabeledStrEnum):
    BERET = "beret", "Beret"
    CAP = "cap", "Cap"
    CHEF = "chef", "Chef hat"
    COWBOY = "cowboy", "Cowboy hat"
    EYEPATCH = "eyepatch", "Eyepatch"
    FLAG = "flag", "Flag"
    GLASSES = "glasses", "Glasses"
    GRADUATION = "graduation", "Graduation cap"
    PARROT = "parrot", "Parrot"
    PARTY = "party", "Party hat"
    PINEAPPLE = "pineapple", "Pineapple"
    SUNGLASSES = "sunglasses", "Sunglasses"
    TOPHAT = "tophat", "Top hat"
    XMAS_ANTLERS = "xmas-antlers", "Christmas antlers"
    XMAS_HAT = "xmas-hat", "Christmas hat"
    XMAS_SCARF = "xmas-scarf", "Christmas scarf"
