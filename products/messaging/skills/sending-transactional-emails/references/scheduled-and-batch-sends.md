# Scheduled and batch sends

Both work with the SDKs and the HTTP API. The SDK names and minimum versions are in [sdks.md](sdks.md).

## Schedule an email

Pass `scheduled_at` (`scheduledAt` in Node.js, `ScheduledAt` in Go and .NET) on either send form to send the email later. Use it when the email belongs to a fixed time, such as a reminder the day before a booking.

- **Time:** an ISO 8601 time with a UTC offset, such as `2026-11-20T09:00:00Z` or `2026-11-20T10:00:00+01:00`, or the language's date-time type. A time without an offset fails before any request: with `invalid_scheduled_at` in most SDKs, a `ValueError` in Python, an `ArgumentError` in Ruby, and a `400` on `scheduled_at` over HTTP. PostHog rounds the time up to the millisecond.
- **Limits:** at most 7 days after the request, or the send fails with `scheduled_too_far`. A time that has passed sends the email now. Only PostHog Cloud schedules emails: the SDKs refuse a scheduled send with `scheduling_requires_cloud` unless the app host is `https://us.posthog.com` or `https://eu.posthog.com`, so a reverse proxy, a custom domain or a self-hosted instance can't schedule. A project where scheduled sends are off answers `400` on `scheduled_at` and sends nothing: keep the timing in the app's own job queue there.
- **No cancel or move:** PostHog can't cancel, move or list a scheduled email yet. When the app may need to call an email off, such as a trial reminder for a person who might upgrade first, keep the timing in the app's own job queue and send without `scheduled_at` when the time comes. Do the same for a time more than 7 days away.
- **Result:** over HTTP a scheduled send answers `202` with `status` `scheduled` and the confirmed `scheduled_at`, or `status` `queued` and no time when the time had passed and the email goes out now. The SDK's result carries the confirmed time, or none when the email goes out now. The status read shows `scheduled` until the email goes out.
- **Retries:** compute the time once and keep it with the idempotency key. The key covers the time, so a retry with another time and the same key answers `idempotency_key_reused`, and a new key would schedule a second email.
- **`schedule_not_confirmed`:** the SDK's error when PostHog accepted the email but didn't confirm its time. The error carries the message ID. Read the email's status with it before you send it again, and never send it again with a new key.

A batch takes no scheduled time. Schedule each email with its own send.

## Send a batch

Use a batch when the app sends the same template to many people at once, such as a daily digest, instead of a loop of sends. Each recipient still gets their own email with its own message ID, so this is for transactional emails each person expects, not for marketing to a list. Marketing emails go through PostHog workflows.

- **Call:** the SDK's batch method (`emails.batch`, see [sdks.md](sdks.md)), or `POST https://<app host>/api/messaging/send/email_batch/` with the secret key and no `Idempotency-Key` header. It takes 1 to 100 recipients per request. Split a longer list in the app.
- **Template form:** `template_id` and shared `template_data`, and for each recipient `to`, `distinct_id`, its own `template_data` and an `idempotency_key`. Over HTTP both data fields are named `message_data`, the shared one and each recipient's, and any other recipient field refuses the whole batch. A recipient's data is merged over the shared data: a top-level key set for the recipient replaces the same key. A batch can also carry content from code (`template_key`, `subject`, `html` and/or `text`), the same for every recipient, with no per-recipient data.
- **Not in a batch:** `cc`, `bcc`, attachments, headers, tags and `scheduled_at`. Send those emails one at a time.
- **Idempotency keys:** give each recipient its own key, built from IDs the app stores with the job, such as `digest:<digest id>:<user id>`, never from the time of the run. Then a rerun of a batch that was cut off, within 24 hours of the first request that used its keys, doesn't send twice. After that, read each recipient's status by its message ID before you send it again. Keys must differ within a batch. Over HTTP each recipient's key is required; the SDKs make one when you leave it out, which covers only the SDK's own retries.
- **Results:** one per recipient, in the order of the request. `queued` means PostHog accepted the email. `failed` carries an error code, such as `recipient_suppressed`, and doesn't stop the other recipients. `unconfirmed` means PostHog may still send it: send that recipient again with the same email and key, within 24 hours of the first request that used the key, as its error's `fix` says, and never with a new key. Over HTTP a result has `status` `queued` or an `error`, and `delivery_unavailable` is unconfirmed.
- **Whole-batch errors:** when PostHog refuses the request as a whole, the SDK's error still holds a result for every recipient. `batch_unavailable`, or a `404` that names no field, means batch sends aren't available for the project, or the template ID is wrong: check the ID, then send each recipient with a single send, its key, and its data merged over the shared data, within 24 hours of the first request that used the key. `content_too_large` with `413` means the request is too big, so split the recipients. With `400` the shared content is too big for a batch, so send those emails one at a time.
- **Rate limits:** each recipient counts against the project's send rate limit.
