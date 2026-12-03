---
npm/hog: patch
---

A failed symbol upload now says which step failed. `upload_failed` is split into `upload_start_failed` when PostHog doesn't start the upload, `storage_upload_failed` when object storage refuses the file, and `storage_unreachable` when object storage doesn't answer. The JSON error carries the HTTP status as `http_status` when there is one.
