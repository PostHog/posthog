# Machine-written.
replay_scanner_machine_fields = [
    "scanner_version",
    "version_changed_at",
    "origin",
    "inline_key",
    "prompt_question",
    "prompt_question_source",
    "prompt_valence",
    "updated_at",
]


# Rewritten on every check; an alert's firing history is read from its own event log instead.
vision_alert_machine_fields = [
    "state",
    "consecutive_failures",
    "last_checked_at",
    "last_notified_at",
    "next_check_at",
    "first_enabled_at",
    # The engine passes this alongside next_check_at on every suppressed check.
    "updated_at",
]


FIELD_EXCLUSIONS = {
    # The reverse relations are listed because the diff reads each one in full; a scanner's
    # observations run to millions of rows, and its alerts carry their own audit trail.
    "ReplayScanner": [
        *replay_scanner_machine_fields,
        "observations",
        "backfills",
        "learned_rulesets",
        "alerts",
    ],
    "VisionAlertConfiguration": [*vision_alert_machine_fields, "events", "matches"],
}


FIELD_WITH_MASKED_CONTENTS = {
    # Observation notes are gated on observation access, which activity_log:read does not imply.
    "ReplayObservation": ["content"],
}


SIGNAL_EXCLUSIONS = {
    "ReplayScanner": replay_scanner_machine_fields,
    "VisionAlertConfiguration": vision_alert_machine_fields,
}
