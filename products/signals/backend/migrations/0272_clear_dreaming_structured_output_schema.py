import json

from django.db import migrations
from django.db.models import Q

SKILL_NAME = "signals-scout-dreaming"

# Every version of `references/structured-output.schema.json` the memory upkeep scout shipped, verbatim
# from the commit named beside it, before the skill stopped recording. The seed stores the file's
# parsed JSON unchanged, so these are the values a seeded config holds. Frozen here, because the file
# is gone from the skill.
SHIPPED_SCHEMAS = [
    # ad3b2eb3536f
    json.loads(
        r"""{
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Dreaming scout record",
    "description": "One change the memory upkeep scout made, or tried to make, to one scratchpad entry. Subject is the owning scout's skill name, and the entry's key goes in `dream_key`, because a key can be longer than a subject may be. Holds no entry content, because entries can hold customer data.",
    "type": "object",
    "additionalProperties": false,
    "required": [
        "dream_record_version",
        "dream_owner_skill",
        "dream_action",
        "dream_key",
        "dream_reason",
        "dream_content_chars_before",
        "dream_content_chars_after",
        "dream_entry_age_days",
        "dream_evidence"
    ],
    "properties": {
        "dream_record_version": {
            "const": "1",
            "description": "Definition version. Charts filter on it, so bump it when a field's meaning changes."
        },
        "dream_owner_skill": {
            "type": "string",
            "maxLength": 200,
            "description": "The `created_by_skill` of the entry the change touched. For a learning or a digest you wrote, the scout whose memory or feedback it came from, or `fleet` when it spans scouts."
        },
        "dream_action": {
            "enum": [
                "retire",
                "set_expiry",
                "correct",
                "record_disagreement",
                "fold",
                "write_learning",
                "write_digest",
                "skip_conflict"
            ],
            "description": "What you did. `fold` is the rewrite of the surviving entry; each entry folded into it is its own `retire` record. `skip_conflict` is a write that `if_updated_at` refused."
        },
        "dream_key": {
            "type": "string",
            "maxLength": 300,
            "description": "The key of the entry the change touched."
        },
        "dream_reason": {
            "enum": [
                "stale",
                "wrong_content",
                "time_boxed",
                "duplicate",
                "superseded",
                "never_read",
                "conflicting_claims",
                "repeated_feedback",
                "evidence_still_holds",
                "digest",
                "write_conflict"
            ],
            "description": "Why. `stale`: the live state no longer matches. `never_read`: the owning scout's runs rebuild or ignore it. `evidence_still_holds`: a learning re-confirmed and extended."
        },
        "dream_content_chars_before": {
            "type": ["integer", "null"],
            "minimum": 0,
            "description": "Length of the entry's content before the change. Null when the change created the entry."
        },
        "dream_content_chars_after": {
            "type": ["integer", "null"],
            "minimum": 0,
            "description": "Length of the entry's content after the change. Null for `skip_conflict`, where nothing was written."
        },
        "dream_entry_age_days": {
            "type": ["number", "null"],
            "minimum": 0,
            "description": "Days since the entry's `updated_at` before the change. Null when the change created the entry."
        },
        "dream_evidence": {
            "type": "string",
            "maxLength": 300,
            "description": "One line naming the evidence, such as a run id, report ids or the read that showed the live state. No entry content."
        }
    }
}
"""
    ),
    # 1214c61f76fd
    json.loads(
        r"""{
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Dreaming scout record",
    "description": "One change the memory upkeep scout made, or tried to make, to one scratchpad entry. Subject is the owning scout's skill name, and the entry's key goes in `dream_key`, because a key can be longer than a subject may be. Holds no entry content, because entries can hold customer data.",
    "type": "object",
    "additionalProperties": false,
    "required": [
        "dream_record_version",
        "dream_owner_skill",
        "dream_action",
        "dream_key",
        "dream_reason",
        "dream_content_chars_before",
        "dream_content_chars_after",
        "dream_entry_age_days",
        "dream_evidence"
    ],
    "properties": {
        "dream_record_version": {
            "const": "1",
            "description": "Definition version. Charts filter on it, so bump it when a field's meaning changes."
        },
        "dream_owner_skill": {
            "type": "string",
            "maxLength": 200,
            "description": "The `created_by_skill` of the entry the change touched. For a learning, a candidate or a digest you wrote, the scout whose memory or feedback it came from, or `fleet` when it spans scouts."
        },
        "dream_action": {
            "enum": [
                "retire",
                "set_expiry",
                "correct",
                "record_disagreement",
                "fold",
                "write_learning",
                "write_candidate",
                "promote_candidate",
                "write_digest",
                "skip_conflict"
            ],
            "description": "What you did. `fold` is the rewrite of the surviving entry; each entry folded into it is its own `retire` record. `write_candidate` starts or extends a candidate. `promote_candidate` is the retirement of a candidate whose learning you wrote, and the learning is its own `write_learning` record. `skip_conflict` is a write that `if_updated_at` refused."
        },
        "dream_key": {
            "type": "string",
            "maxLength": 300,
            "description": "The key of the entry the change touched."
        },
        "dream_reason": {
            "enum": [
                "stale",
                "wrong_content",
                "time_boxed",
                "duplicate",
                "superseded",
                "never_read",
                "conflicting_claims",
                "repeated_feedback",
                "verdict_placed",
                "evidence_still_holds",
                "digest",
                "write_conflict"
            ],
            "description": "Why. `stale`: the live state no longer matches. `never_read`: the owning scout's runs rebuild or ignore it. `verdict_placed`: a candidate started or extended with a verdict below the bar. `evidence_still_holds`: a learning re-confirmed and extended."
        },
        "dream_content_chars_before": {
            "type": ["integer", "null"],
            "minimum": 0,
            "description": "Length of the entry's content before the change. Null when the change created the entry."
        },
        "dream_content_chars_after": {
            "type": ["integer", "null"],
            "minimum": 0,
            "description": "Length of the entry's content after the change. Null for `skip_conflict`, where nothing was written."
        },
        "dream_entry_age_days": {
            "type": ["number", "null"],
            "minimum": 0,
            "description": "Days since the entry's `updated_at` before the change. Null when the change created the entry."
        },
        "dream_evidence": {
            "type": "string",
            "maxLength": 300,
            "description": "One line naming the evidence, such as a run id, report ids or the read that showed the live state. No entry content."
        }
    }
}
"""
    ),
    # 59300b2b5921
    json.loads(
        r"""{
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Dreaming scout record",
    "description": "One change the memory upkeep scout made, or tried to make, to one scratchpad entry. Subject is the owning scout's skill name, and the entry's key goes in `dream_key`, because a key can be longer than a subject may be. Holds no entry content, because entries can hold customer data.",
    "type": "object",
    "additionalProperties": false,
    "required": [
        "dream_record_version",
        "dream_owner_skill",
        "dream_action",
        "dream_key",
        "dream_reason",
        "dream_content_chars_before",
        "dream_content_chars_after",
        "dream_entry_age_days",
        "dream_evidence"
    ],
    "properties": {
        "dream_record_version": {
            "const": "1",
            "description": "Definition version. Charts filter on it, so bump it when a field's meaning changes."
        },
        "dream_owner_skill": {
            "type": "string",
            "maxLength": 200,
            "description": "The `created_by_skill` of the entry the change touched. For a learning, an evidence key or a digest you wrote, the scout whose memory or feedback it came from, or `fleet` when it spans scouts."
        },
        "dream_action": {
            "enum": [
                "retire",
                "set_expiry",
                "correct",
                "record_disagreement",
                "fold",
                "write_learning",
                "write_candidate",
                "promote_candidate",
                "write_digest",
                "skip_conflict"
            ],
            "description": "What you did. `fold` is the rewrite of the surviving entry; each entry folded into it is its own `retire` record. `write_candidate` starts or extends an evidence key (`dream:evidence:`); the name predates the prefix. `promote_candidate` is no longer written, because writing a learning leaves its evidence key in place. `skip_conflict` is a write that `if_updated_at` refused."
        },
        "dream_key": {
            "type": "string",
            "maxLength": 300,
            "description": "The key of the entry the change touched."
        },
        "dream_reason": {
            "enum": [
                "stale",
                "wrong_content",
                "time_boxed",
                "duplicate",
                "superseded",
                "never_read",
                "conflicting_claims",
                "repeated_feedback",
                "verdict_placed",
                "evidence_still_holds",
                "digest",
                "write_conflict"
            ],
            "description": "Why. `stale`: the live state no longer matches. `never_read`: the owning scout's runs rebuild or ignore it. `verdict_placed`: an evidence key started or extended with a verdict. `evidence_still_holds`: a learning re-confirmed and rewritten."
        },
        "dream_content_chars_before": {
            "type": ["integer", "null"],
            "minimum": 0,
            "description": "Length of the entry's content before the change. Null when the change created the entry."
        },
        "dream_content_chars_after": {
            "type": ["integer", "null"],
            "minimum": 0,
            "description": "Length of the entry's content after the change. Null for `skip_conflict`, where nothing was written."
        },
        "dream_entry_age_days": {
            "type": ["number", "null"],
            "minimum": 0,
            "description": "Days since the entry's `updated_at` before the change. Null when the change created the entry."
        },
        "dream_evidence": {
            "type": "string",
            "maxLength": 300,
            "description": "One line naming the evidence, such as a run id, report ids or the read that showed the live state. No entry content."
        }
    }
}
"""
    ),
]


def clear_shipped_schema(apps, schema_editor):
    """Clear the structured-output schema the memory upkeep scout was seeded with.

    The seed only fills a null column, so a config seeded before the skill dropped its schema keeps
    it, and its runs are still told to record. Only a value equal to a shipped version is cleared: any
    other schema was set by a person, and stays.
    """
    SignalScoutConfig = apps.get_model("signals", "SignalScoutConfig")
    matches_shipped = Q()
    for schema in SHIPPED_SCHEMAS:
        matches_shipped |= Q(structured_output_schema=schema)
    # `update()`, not `save()`: clearing a seeded default must not bump `updated_at` or write an
    # activity log entry nobody made.
    SignalScoutConfig._default_manager.filter(matches_shipped, skill_name=SKILL_NAME).update(
        structured_output_schema=None
    )


class Migration(migrations.Migration):
    dependencies = [
        ("signals", "0271_signalreport_brief"),
    ]

    operations = [
        # Reverse is a noop: which configs held which version is not recorded, and a restored schema
        # would turn recording back on for a scout that no longer ships it.
        migrations.RunPython(clear_shipped_schema, migrations.RunPython.noop, elidable=True),
    ]
