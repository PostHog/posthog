# v2 boards log under the "Dashboard" scope. Classic dashboards have no `spec`, `versions` or `title`, so these only
# touch boards. `title` is renamed so the describer shows a board rename like a dashboard one.
FIELD_EXCLUSIONS = {
    "Dashboard": ["spec", "versions"],
    # The repo invariant checks exclusions by model name, so the board's team-scoped versions are listed under it too.
    "DashboardV2Board": ["versions"],
}

FIELD_NAME_OVERRIDES = {
    "Dashboard": {"title": "name"},
}

SIGNAL_EXCLUSIONS = {
    "Dashboard": ["last_accessed_at"],
}
