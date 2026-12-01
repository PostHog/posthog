MAX_ACTION_REDIRECTS = 512


def compute_action_redirects(
    old_actions: list[dict],
    old_edges: list[dict],
    new_actions: list[dict],
    existing: dict[str, str] | None,
) -> dict[str, str] | None:
    """Diff the old graph against the new one and return the merged redirect map, or None when empty.

    For each action id deleted by this edit, walk the old graph's continue edges (skipping through
    other deleted nodes) to the first id that survives in the new graph. Dead ends — no continue
    edge, a cycle, or everything downstream deleted too — are omitted, so the worker's graceful-exit
    fallback keeps handling them and `exited_workflow_changed` keeps measuring true dead ends.

    The result is normalized against the new graph, folding in `existing` (the map from prior
    edits): entries whose key was re-added are pruned, entries whose target was deleted by this edit
    are rewritten through this edit's redirects (or dropped when the target has no survivor). The
    invariant this maintains: every value references an action present in the same row's `actions`,
    so a run any number of edits behind resolves in exactly one lookup.
    """
    old_ids = {action["id"] for action in old_actions if action.get("id")}
    new_ids = {action["id"] for action in new_actions if action.get("id")}

    continue_targets: dict[str, str] = {}
    for edge in old_edges:
        source, target = edge.get("from"), edge.get("to")
        if edge.get("type") == "continue" and source and target and source not in continue_targets:
            continue_targets[source] = target

    resolved: dict[str, str | None] = {}
    fresh: dict[str, str] = {}
    for deleted_id in old_ids - new_ids:
        path = [deleted_id]
        on_path = {deleted_id}
        survivor: str | None = None
        cursor = continue_targets.get(deleted_id)
        while cursor is not None:
            if cursor in new_ids:
                survivor = cursor
                break
            if cursor in resolved:
                survivor = resolved[cursor]
                break
            if cursor in on_path:
                break
            path.append(cursor)
            on_path.add(cursor)
            cursor = continue_targets.get(cursor)
        for node in path:
            resolved[node] = survivor
        if survivor is not None:
            fresh[deleted_id] = survivor

    merged: dict[str, str] = {}
    for key, target in (existing or {}).items():
        if key in new_ids:
            continue
        if target in new_ids:
            merged[key] = target
        elif target in fresh:
            merged[key] = fresh[target]
    merged.update(fresh)

    if len(merged) > MAX_ACTION_REDIRECTS:
        merged = dict(list(merged.items())[-MAX_ACTION_REDIRECTS:])

    return merged or None
