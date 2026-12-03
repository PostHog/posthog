---
npm/hog: patch
---

A release lookup or creation that PostHog refuses with 401 or 403 now fails as `access_denied`. On a 403, the hint says where to add the `error_tracking:write` scope for the credentials in use: the trusted workload policy for a CI job, `hog auth add` for a login, or the personal API key's settings. Any other command that PostHog refuses with 403 for a personal API key now names the same settings page. Other release failures keep their codes, and the JSON error carries the HTTP status as `http_status`.
