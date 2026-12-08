# Scheduling a flag change

Call `scheduled-changes-create` with:

- `record_id`: the flag's id.
- `model_name`: `"FeatureFlag"`.
- `payload`: one of the payloads below.
- `scheduled_at`: the time the person asked for, with its offset. If that time has already passed, ask for a new one instead of creating the schedule.

Use the payload for the change:

- To turn the flag on: `{"operation": "update_status", "value": true}`.
- To widen a rollout: `{"operation": "add_release_condition", "value": {"groups": [...]}}`. The new group sits next to the current ones, so copy the whole current condition, including `aggregation_group_type_index` and `variant`, and change only `rollout_percentage`.
- To change variants: `{"operation": "update_variants", "value": {"variants": [...], "payloads": {...}}}`. The change replaces the payloads, so copy the current payload of each variant you keep. Leave out a removed variant's payload, and move a renamed variant's payload to its new key, because the schedule fails on a payload key that matches no variant.
  The change leaves release conditions as they are. If a condition sends people to a variant you'd remove or rename, don't schedule it. Offer to change the variants and that condition together instead.

Before you schedule a new condition or variants, show them to the person, with who a condition reaches from `feature-flags-user-blast-radius-create`.
That tool reads only the condition's properties. For a condition with an `aggregation_group_type_index`, pass that value as the tool's `group_type_index`, so it counts groups, not people.
Say the schedule applies exactly what you showed, even if someone changes the flag's targeting before then. Anyone who changes it first can review or cancel the schedule on the flag's page.

If the response's `change_request` isn't null, tell the person the change needs approval before that time, or it won't happen.
