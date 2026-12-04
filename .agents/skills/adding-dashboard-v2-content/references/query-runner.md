# A query runner for a dashboards v2 panel

A panel type that lists one product's data, such as session recordings or support tickets, runs its own query kind through the query batch.
Its query runner needs four things the chart query runners get from the base class or never needed.
`RecordingsQueryRunner` in `products/session_replay/backend/queries/recordings_query_runner.py` does all four; read it alongside this page.

## Check product access on every request

Override `validate_query_runner_access(user)` and assert viewer access to the product's resource, such as `session_recording`.
The query endpoint serves a cached result without building the query again, so a check made while building it never runs on a cache hit.
This hook runs on hits too.

Add the panel type to `PANEL_PRODUCT_ACCESS` in `products/dashboards/backend/v2/boards.py` as well, so a save that adds or changes such a tile without access is refused.

## Apply the dashboard's filters yourself when the query has no `dateRange`

The base `apply_dashboard_filters` only narrows queries that have a `dateRange`.
A query kind with its own date fields, such as `date_from` and `date_to`, overrides it:

- Set each end only when the dashboard gives it, so a filter with only an end keeps the query's start.
- Append the dashboard's property filters to the query's own.
- Leave out the parts the panel type ignores, such as a breakdown, and list them in the frontend's ignored filter kinds.

## Put anything resolved per user into the cache key

A query may name a saved object, such as a collection, a saved filter or a tickets view, that the runner looks up when it runs.
That lookup depends on who asks and on the object's current contents.
The cache key holds only the query and the team, so without more, one user reads another's result and a changed object serves a stale list.

- Override `get_cache_payload()` and add what the lookup resolved to, such as the merged query or the list of ids.
- Add anything else per user that changes the result, such as a restricted person property.
- An object the user can't view, or that is gone, matches nothing. Never fall back to the unscoped query.

## Return only the fields a panel draws

Results are cached and shared. Add a person's email, not every person property, and leave it out for a user restricted from that property.

## Before you report done

- A test calls `validate_query_runner_access` with a member who has no access to the product and expects it to raise.
- A test shows that the cache key changes when the saved object's contents change and when the user changes.
- A test applies a dashboard range and a dashboard property filter, then checks the rows that come back, not only the fields the runner set.
