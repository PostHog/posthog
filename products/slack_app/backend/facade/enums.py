from posthog.enums import LabeledStrEnum


class SlackSetupStepKey(LabeledStrEnum):
    AI_CONSENT = "ai_consent", "AI data processing"
    DEFAULT_PROJECT = "default_project", "Default project"
    CHANNELS = "channels", "Channels"


class SlackReactionKind(LabeledStrEnum):
    WORKING = "working", "Working"
    DONE = "done", "Done"
    ERROR = "error", "Error"
    POLITE = "polite", "Thank-you reaction"


class SlackCustomEmojiStatus(LabeledStrEnum):
    """Whether the emoji picker could list the workspace's custom emoji."""

    LOADED = "loaded", "Custom emoji loaded"
    MISSING_SCOPE = "missing_scope", "The install cannot read custom emoji"
    UNAVAILABLE = "unavailable", "Slack did not answer"


class SlackUntaggedMode(LabeledStrEnum):
    """What PostHog does with a message that does not tag it. The values match ``UntaggedFollowupMode``.

    The labels differ from that model enum on purpose: drf-spectacular cannot tell apart two classes with
    the same values and labels, and then names neither in the OpenAPI schema."""

    AUTO = "auto", "Answer automatically"
    ASK = "ask", "Ask first"
    NEVER = "never", "Never answer"


class SlackChannelQuestionMode(LabeledStrEnum):
    """What PostHog does with an untagged question in a channel. ``ask`` and ``never`` make each person's mode
    stricter. ``auto`` applies only to people who never picked a mode. The values match ``UntaggedFollowupMode``."""

    AUTO = "auto", "Answers automatically"
    ASK = "ask", "Asks before answering"
    NEVER = "never", "Only answers @-mentions"


class SlackThreadJoinMode(LabeledStrEnum):
    """What PostHog does when someone else tags it in a thread a person started. The values match
    ``ThreadJoinMode``, and the labels differ from it for the reason ``SlackUntaggedMode`` gives."""

    NEVER = "never", "Ignore others"
    ASK_PER_PERSON = "ask_per_person", "Ask for each person"
    ASK_PER_THREAD = "ask_per_thread", "Ask once for each thread"
    ALLOW = "allow", "Allow anyone"


class SlackChannelWelcomeMode(LabeledStrEnum):
    """Where the greeting goes when someone adds the app to a channel. The values match ``ChannelWelcomeMode``, and
    the labels differ from it for the reason ``SlackUntaggedMode`` gives."""

    CHANNEL = "channel", "Post in the channel"
    INVITER = "inviter", "Only the person who added the app"
    OFF = "off", "No greeting"


class SlackReplyDefault(LabeledStrEnum):
    """A personal reply setting that falls back to a workspace default when the person never picked."""

    UNTAGGED_FOLLOWUP_MODE = "untagged_followup_mode", "Untagged replies in a person's threads"
    UNTAGGED_QUESTION_MODE = "untagged_question_mode", "Untagged questions in channels"
    THREAD_JOIN_MODE = "thread_join_mode", "Others in a person's threads"


class SlackChatGPTAppsMode(LabeledStrEnum):
    """Whether Slack runs on a person's ChatGPT plan may use the apps connected to that plan. The values
    match ``ChatGPTAppsMode``, and the labels differ from it for the reason ``SlackUntaggedMode`` gives."""

    OFF = "off", "Apps off"
    UNTIL_JOIN = "until_join", "Apps on until someone else joins"
    ALWAYS = "always", "Apps always on"


class SlackSetupEntry(LabeledStrEnum):
    SLACK_PAGE = "slack_page", "The Slack page in PostHog"
    OTHER = "other", "Another place, such as a channel picker"
