"""Contract types for logs: what this product hands to its consumers."""

from posthog.dataclasses import frozen


@frozen
class LogsConfigValues:
    """A team's logs settings as plain values, in the shape the logs settings endpoint serves."""

    logs_distinct_id_attribute_key: str
    logs_distinct_id_attribute_keys: tuple[str, ...]
    logs_session_id_attribute_keys: tuple[str, ...]
    logs_pattern_message_keys: tuple[str, ...]
