"""Session replay's rate limits on dashboard widgets. Dashboards finds this module by name."""

from products.session_replay.backend.presentation.rate_limits import get_replay_listing_throttle_error

# A replay list widget runs the recordings listing query, so the listing throttles bound it too.
WIDGET_RATE_LIMITS = {"session_replay_list": get_replay_listing_throttle_error}
