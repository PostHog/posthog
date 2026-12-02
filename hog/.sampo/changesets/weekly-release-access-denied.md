---
npm/hog: patch
---

A release lookup or creation that PostHog refuses with 401 or 403 now fails as `access_denied`, with a hint to check that the key has the `error_tracking:write` scope. Other release failures keep their codes, and the JSON error carries the HTTP status as `http_status`.
