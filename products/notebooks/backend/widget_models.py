from posthog.enums import LabeledStrEnum


class WidgetModel(LabeledStrEnum):
    CLAUDE_HAIKU_5_5 = "claude-haiku-5-5", "claude-haiku-5-5"
    CLAUDE_SONNET_5 = "claude-sonnet-5", "claude-sonnet-5"
    CLAUDE_SONNET_5_5 = "claude-sonnet-5-5", "claude-sonnet-5-5"
    CLAUDE_OPUS_5_5 = "claude-opus-5-5", "claude-opus-5-5"


DEFAULT_WIDGET_MODEL = WidgetModel.CLAUDE_SONNET_5_5.value


# Each label repeats its value, because the API documents these choices as plain values.
class LifecycleStatus(LabeledStrEnum):
    AWAITING_GENERATION = "awaiting_generation", "awaiting_generation"
    GENERATING = "generating", "generating"
    BUILDING = "building", "building"
    READY = "ready", "ready"
    FAILED = "failed", "failed"
    INCOMPATIBLE = "incompatible", "incompatible"


MAX_WIDGET_PROMPT_LENGTH = 20_000
MAX_WIDGET_EFFECTIVE_PROMPT_LENGTH = 50_000
