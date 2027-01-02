# PostHog SDKs for transactional email

Read the section for the backend's language. Each SDK sends both of the skill's **Send forms** with one `send` call, and every SDK sends a batch with one batch call. Each section below gives the fields' names in that SDK and the minimum version that takes every field named here. Every SDK also takes an idempotency key, retries network errors, rate limits and a `503` with that key, and doesn't retry a `not_found` from a status read.

The **Scheduled send** and **Batch** lines give the version that each needs, which is later than the send's. Every SDK refuses a scheduled send with `scheduling_requires_cloud` when the app host isn't PostHog Cloud, and reports `schedule_not_confirmed` with the message ID when PostHog didn't confirm the time. A batch result holds one result per recipient, in order, each with its position, `to`, idempotency key, status (`queued`, `failed` or `unconfirmed`), message ID and error. When PostHog refuses the batch as a whole, the SDK's batch error still holds every recipient's result.

## Node.js

- **Package:** `posthog-node`, version `5.71.0` or later.
- **Client:** `new PostHog(projectToken, { host, secretKey })`. On a self-hosted instance, set `appHost` to the PostHog app URL. The client polls feature flag definitions with the secret key, so a client that only sends email sets `enableLocalEvaluation: false`, unless the key also has the feature flag read scope.
- **Code send:** `posthog.emails.send({ templateKey, to, subject, html, text, distinctId, idempotencyKey })`, with `from`, `replyTo`, `sensitive` and `tracking` optional, such as `tracking: { engagement: false }`. In place of `html`, it takes `react` with a React Email element, which needs `@react-email/render` installed next to `posthog-node`.
- **Template send:** `posthog.emails.send({ to, templateId, templateData, distinctId, idempotencyKey })`.
- **Result:** `{ data, error }`. It doesn't throw on an API error. `data.id` is the message ID, and `error.code` is the error code.
- **Status:** `posthog.emails.get(messageId)` returns `{ data, error }`.
- **Scheduled send:** `scheduledAt` on either form, a `Date` or an ISO 8601 string with an offset, in `6.6.0` or later. `data.scheduledAt` is the confirmed time, or `null` when the email goes out now.
- **Batch:** `posthog.emails.batch({ templateId, templateData }, [{ to, distinctId, templateData, idempotencyKey }])`, in `6.7.0` or later (requires Node.js `22.22.0` or later; apps on older Node.js runtimes or older `posthog-node` versions use `POST /api/messaging/send/email_batch/` over HTTP). It returns `{ data, error }`: `data.results` holds each recipient; request failures carry per-recipient results in `error.results`, while pre-request validation errors (such as duplicate recipient keys returning `invalid_idempotency_key`) leave `error.results` undefined and must be handled from `error.code`.

## Python

- **Package:** `posthog` (`posthog[async]` for `AsyncPosthog`), version `7.89.0` or later.
- **Client:** `Posthog(project_token, host=..., secret_key=...)`. On a self-hosted instance, set `app_host`. With the secret key set, the client loads flag definitions from its host with it when it evaluates a flag.
- **Code send:** `posthog.emails.send(template_key=..., to=..., subject=..., html=..., text=..., distinct_id=..., idempotency_key=...)`, with `from_`, `reply_to`, `sensitive` and `tracking` optional, such as `tracking={"engagement": False}`.
- **Template send:** `posthog.emails.send(to=..., template_id=..., template_data=..., distinct_id=..., idempotency_key=...)`.
- **Result:** a `SendEmailResult` with `id`. It raises `EmailError`, imported from `posthog.emails`, with `code`.
- **Status:** `posthog.emails.get(message_id)` returns an `EmailStatus`.
- **Scheduled send:** `scheduled_at=` on either form, a timezone-aware `datetime` or an ISO 8601 string with an offset, in `8.13.0` or later. The result's `status` is `scheduled` or `queued`, and `scheduled_at` is the confirmed time.
- **Batch:** `posthog.emails.batch(template_id=..., template_data=..., recipients=[{"to": ..., "distinct_id": ..., "template_data": ..., "idempotency_key": ...}])`, in `8.13.0` or later. It returns a `SendBatchResult` with `results`, and raises `EmailBatchError`, with `results`, when PostHog refuses the batch as a whole.

## Go

- **Package:** `github.com/posthog/posthog-go/v2`. A project still on posthog-go 1.x uses `github.com/posthog/posthog-go`, version `v1.43.0` or later.
- **Client:** `posthog.NewWithConfig(projectToken, posthog.Config{Endpoint: ..., SecretKey: ...})`. On a self-hosted instance, set `AppHost`. With `SecretKey` set, the client polls flag definitions with it, so give the key the feature flag read scope too, or it logs a failed poll each time.
- **Code send:** `client.Emails().Send(ctx, posthog.CodeEmail{To, TemplateKey, Subject, HTML, Text, DistinctID, IdempotencyKey})`, with `From`, `ReplyTo`, `Sensitive` (`posthog.Ptr(true)`) and `Tracking` optional, such as `posthog.EmailTrackingWith(posthog.EmailTrackingOptions{Engagement: posthog.Ptr(false)})`.
- **Template send:** `client.Emails().Send(ctx, posthog.TemplateEmail{To, TemplateID, TemplateData, DistinctID, IdempotencyKey})`.
- **Result:** a `*posthog.SendEmailResult` with `ID`, and an error that is a `*posthog.EmailError` with `Code`.
- **Status:** `client.Emails().Get(ctx, messageID)` returns a `*posthog.EmailStatus`.
- **Scheduled send:** `ScheduledAt` (a `time.Time`) on `posthog.TemplateEmail` or `posthog.CodeEmail`, in `v2.14.0` or later. posthog-go 1.x can't schedule. The result's `Status` is `scheduled` or `queued`, and `ScheduledAt` is the confirmed time.
- **Batch:** `client.Emails().Batch(ctx, posthog.TemplateEmailBatch{TemplateID: ..., TemplateData: ..., Recipients: []posthog.BatchRecipient{{To: ..., DistinctID: ..., TemplateData: ..., IdempotencyKey: ...}}})`, in `v2.14.0` or later. It returns a `*posthog.SendBatchResult` with `Results`. When PostHog refuses the batch as a whole, it returns both a result with every recipient and the `*posthog.EmailError`.

## Ruby

- **Package:** the `posthog-ruby` gem, version `3.33.0` or later.
- **Client:** `PostHog::Client.new({ api_key: ..., host: ..., secret_key: ... })`. On a self-hosted instance, set `app_host`. With `secret_key` set, the client loads flag definitions with it when it starts, so give the key the feature flag read scope too.
- **Code send:** `client.emails.send(to:, template_key:, subject:, html:, text:, distinct_id:, idempotency_key:)`, with `from:`, `reply_to:`, `sensitive:` and `tracking:` optional, such as `tracking: { engagement: false }`.
- **Template send:** `client.emails.send(to:, template_id:, template_data:, distinct_id:, idempotency_key:)`.
- **Result:** a `SendResult` with `id`. It raises `PostHog::EmailError`, with `code`.
- **Status:** `client.emails.get(message_id)` returns a `Status`.
- **Scheduled send:** `scheduled_at:` on either form, a `Time` or an ISO 8601 string with an offset, in `3.44.0` or later. The result's `status` is `scheduled` or `queued`, and `scheduled_at` is the confirmed time.
- **Batch:** `client.emails.batch(template_id:, template_data:, recipients: [{ to:, distinct_id:, template_data:, idempotency_key: }])`, in `3.44.0` or later. It returns a `BatchResult` with `results`, and raises `PostHog::EmailBatchError`, with `results`, when PostHog refuses the batch as a whole.

## PHP

- **Package:** `posthog/posthog-php` with Composer, version `4.24.0` or later.
- **Client:** `PostHog::init($projectToken, ['host' => ...], secretKey: ...)`. On a self-hosted instance, set the `app_host` option. With `secretKey` set, the client loads flag definitions with it when it starts: give the key the feature flag read scope too, or build the client with `loadFeatureFlags: false` in a process that only sends email.
- **Code send:** `PostHog::emails()->send(['to' => ..., 'template_key' => ..., 'subject' => ..., 'html' => ..., 'text' => ..., 'distinct_id' => ..., 'idempotency_key' => ...])`, with `'from'`, `'reply_to'`, `'sensitive'` and `'tracking'` optional, such as `'tracking' => ['engagement' => false]`.
- **Template send:** `PostHog::emails()->send(['to' => ..., 'template_id' => ..., 'template_data' => [...], 'distinct_id' => ..., 'idempotency_key' => ...])`.
- **Result:** a `SendEmailResult`, with `getId()`. It throws `PostHog\EmailError`, with `getErrorCode()`.
- **Status:** `PostHog::emails()->get($messageId)`.
- **Scheduled send:** `'scheduled_at'` on either form, a `DateTimeInterface` or an ISO 8601 string with an offset, in `4.33.0` or later. The result's `getStatus()` is `scheduled` or `queued`.
- **Batch:** `PostHog::emails()->batch(['template_id' => ..., 'template_data' => [...], 'recipients' => [['to' => ..., 'distinct_id' => ..., 'template_data' => [...], 'idempotency_key' => ...]]])`, in `4.33.0` or later. It returns a `SendBatchResult`, and throws `PostHog\EmailBatchError`, with `getResults()`, when PostHog refuses the batch as a whole.

## .NET

- **Package:** `PostHog` on NuGet, version `2.24.0` or later.
- **Client:** set `SecretKey` on `PostHogOptions`. With ASP.NET's `builder.AddPostHog()`, set `PostHog:SecretKey` in configuration and inject `IPostHogEmails`. Otherwise use `posthog.Emails` on a `PostHogClient`. On a self-hosted instance, set `AppHost`. With the secret key set, the client loads flag definitions from its host with it when it evaluates a flag.
- **Code send:** `await emails.SendAsync(new SendCodeEmailOptions { To, TemplateKey, Subject, Html, Text, DistinctId, IdempotencyKey })`, with `From`, `ReplyTo`, `Sensitive` and `Tracking` optional, such as `Tracking = new EmailTracking { Engagement = false }`.
- **Template send:** `await emails.SendAsync(new SendTemplateEmailOptions { To, TemplateId, TemplateData, DistinctId, IdempotencyKey })`.
- **Result:** a `SendEmailResult` with `Id`. It throws `EmailException`, with `Code`.
- **Status:** `await emails.GetAsync(messageId)` returns an `EmailStatus`.
- **Scheduled send:** `ScheduledAt` (a `DateTimeOffset`) on either options class, in `2.33.0` or later. The result's `ScheduledAt` is the confirmed time, or `null` when the email goes out now.
- **Batch:** `await emails.BatchAsync(new SendTemplateBatchOptions { TemplateId = ..., TemplateData = ..., Recipients = [new BatchRecipient { To = ..., DistinctId = ..., TemplateData = ..., IdempotencyKey = ... }] })`, in `2.33.0` or later. It returns a `SendBatchResult` with `Results`, and throws `EmailBatchException`, with `Results`, when PostHog refuses the batch as a whole.

## Rust

- **Package:** the `posthog-rs` crate, version `0.32.0` or later.
- **Client:** `ClientOptionsBuilder::default().api_key(...).host(...).secret_key(...)`. On a self-hosted instance, set `app_host`. The client loads flag definitions only with `enable_local_evaluation` on.
- **Code send:** `posthog.emails().send(CodeEmail::new(to, template_key, subject).html(...).text(...).distinct_id(...).idempotency_key(...))`, with `.from(...)`, `.reply_to(...)`, `.sensitive(...)` and `.tracking(...)` optional, such as `.tracking(EmailTrackingOptions::new().engagement(false))`.
- **Template send:** `posthog.emails().send(TemplateEmail::new(to, template_id).template_data(...).distinct_id(...).idempotency_key(...))`.
- **Result:** a `SendEmailResult` with `id`, or a `posthog_rs::EmailError`, with `code()`.
- **Status:** `posthog.emails().get(message_id)` returns an `EmailStatus`.
- **Scheduled send:** `.scheduled_at(...)` with a `chrono::DateTime` on `TemplateEmail` or `CodeEmail`, in `1.17.0` or later. The result's `status()` is `Scheduled` or `Queued`, and `scheduled_at` is the confirmed time.
- **Batch:** `posthog.emails().batch(TemplateBatch::new(template_id, recipients).template_data(...))`, with each recipient `BatchRecipient::new(to).distinct_id(...).template_data(...).idempotency_key(...)`, in `1.17.0` or later. It returns a `SendBatchResult` with `results`, or an `EmailError` whose `batch_result()` holds every recipient.

## Elixir

- **Package:** `posthog` from Hex, in `mix.exs`, version `2.21.0` or later.
- **Client:** set `secret_key` in the `:posthog` config, next to `api_host` and `api_key`. On a self-hosted instance, set `app_host`. With `secret_key` set, the SDK loads flag definitions with it when it starts: give the key the feature flag read scope too, or set `enable_local_evaluation: false`.
- **Code send:** `PostHog.Emails.send(to: ..., template_key: ..., subject: ..., html: ..., text: ..., distinct_id: ..., idempotency_key: ...)`, with `from:`, `reply_to:`, `sensitive:` and `tracking:` optional, such as `tracking: %{engagement: false}`.
- **Template send:** `PostHog.Emails.send(to: ..., template_id: ..., template_data: %{...}, distinct_id: ..., idempotency_key: ...)`.
- **Result:** `{:ok, result}` with `result.id`, or `{:error, %PostHog.Emails.Error{}}`, with `code`.
- **Status:** `PostHog.Emails.get(message_id)` returns `{:ok, %PostHog.Emails.Status{}}` or `{:error, error}`.
- **Scheduled send:** `scheduled_at:` on either form, a `DateTime` or an ISO 8601 string with an offset, in `2.28.0` or later. The result's `:status` is `"scheduled"` or `"queued"`, and `:scheduled_at` is the confirmed time.
- **Batch:** `PostHog.Emails.batch(template_id: ..., template_data: %{...}, recipients: [%{to: ..., distinct_id: ..., template_data: %{...}, idempotency_key: ...}])`, in `2.28.0` or later. It returns `{:ok, %PostHog.Emails.BatchResult{results: results}}`, or `{:error, %PostHog.Emails.BatchError{}}`, with `:results`, when PostHog refuses the batch as a whole.
