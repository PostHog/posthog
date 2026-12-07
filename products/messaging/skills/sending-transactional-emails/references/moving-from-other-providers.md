# Moving transactional emails from another provider

Move one email at a time. Pick a low-risk email first, switch it, check a few real sends, then move the next one.

## Find where the email lives

Keep the email in the app's code unless the user chose a PostHog template. First find where the email lives today:

| Provider                  | What the code sends today                                                   | Where the email lives |
| ------------------------- | --------------------------------------------------------------------------- | --------------------- |
| Resend, Mandrill, Brevo   | Often a subject and an HTML body, or a React Email component, built in code | Code                  |
| nodemailer or SMTP        | A subject and a body built in code                                          | Code                  |
| Amazon SES                | A template name and template data, or a raw subject and body                | Provider, or code     |
| SendGrid                  | `templateId`, `to`, `dynamicTemplateData`                                   | Provider              |
| Postmark                  | `TemplateAlias` or `TemplateId`, `To`, `TemplateModel`                      | Provider              |
| Mailgun                   | `template`, `to`, `h:X-Mailgun-Variables`                                   | Provider              |
| Loops                     | `transactionalId`, `email`, `dataVariables`                                 | Provider              |
| Customer.io transactional | `transactional_message_id`, `to`, `identifiers`, `message_data`             | Provider              |

Every row becomes the same PostHog send. Its fields are in the skill's **Send forms**, under **Send from code**.

## Move the content

- **An email built in code** stays where it is. Only the send call changes, and it keeps the subject and the HTML and text bodies the old send passed. When the old send passed a React Email component, render it to HTML in the app and pass that as `html`.
- **An email stored at the provider** becomes code: export its HTML, or ask the user for it or a screenshot if you can't read it, and write it as a function in the repo that takes the values the provider's template variables held. When the app uses React Email, write it as a component. Keep the same logo, colors, and layout.
- **For a PostHog template** instead, recreate the email with the skill's **Design it in PostHog** steps, starting from the email the provider sends today. Rename the placeholders to Liquid: a variable `name` becomes `{{ variables.name }}`. The template can't read person properties, so pass every value in `templateData`. Values that the old template computed, such as loops or conditions, become Liquid tags, and logic that needs backend data stays in the backend.

## Check before the switch

- **What the send can't carry:** A PostHog send takes only the fields in the skill's **Send from code** section, for one `to` recipient. If the old send passes anything else, tell the user what the switch would drop before you change the call.
- **Scheduled sends:** Resend's `scheduledAt` and SendGrid's `send_at` map to `scheduled_at`, as **Schedule an email** in [scheduled-and-batch-sends.md](scheduled-and-batch-sends.md) says. Pass an ISO 8601 time with a UTC offset: convert SendGrid's Unix timestamp, and a Resend time in words such as `in 1 hour`, to one. PostHog schedules at most 7 days ahead, only on PostHog Cloud, and can't cancel or move a scheduled email yet. When the app schedules further ahead, or cancels or moves scheduled emails, such as with Resend's `emails.cancel` or `emails.update` or a SendGrid `batch_id`, keep the timing in the app's own job queue and send without `scheduled_at`.
- **Batches:** Resend's `batch.send` maps to `emails.batch`, as **Send a batch** in [scheduled-and-batch-sends.md](scheduled-and-batch-sends.md) says, when every email of the batch is the same email to up to 100 recipients: one PostHog template with per-recipient data, or the same content from code, with the same `from`, `reply_to` and other settings. A `template_id` batch takes its sender and reply-to address from the saved template, so they must match what the Resend batch sent. A code batch takes `from` and `reply_to` but sends the same body to everyone, so when the template's settings don't match and each email carries its own values, such as an order number, render each email and send it with its own single send. When the emails of one batch differ in subject, body, sender or reply-to address, group the ones that match into batches, or send each with its own single send and its own idempotency key. Split a batch of more than 100 recipients into several. Filter out any manually suppressed or complaint-blocked recipients in the app before calling `emails.batch` or falling back to single sends, as **Suppressions** below says.
- **Sender:** The sending domain must be verified in PostHog, even if it already sends with the other provider. The app shows the DNS records to add.
- **Suppressions:** Addresses that the old provider suppressed after bounces or complaints are not in PostHog's suppression list. Ask the user whether to add them before high-volume emails move. For Resend, the `migrating-from-email-providers` skill imports them with templates and unsubscribes. PostHog transactional sends (both single and batch) block only hard-bounced addresses, not manual or complaint suppressions, so filter out manually suppressed and complaint-blocked recipients in the app before sending single emails, batches, or single-send fallbacks.
- **Errors:** Map the old provider's error handling to PostHog's error codes, such as `recipient_suppressed`, `recipient_unreachable`, and `quota_limited`. A code that means "don't retry" must not go back into a retry loop.
- **Retries:** Keep one idempotency key for each email across retries, so a retry after a timeout doesn't send twice.
- **Volume:** Transactional emails count toward the project's sending allowance and email quota. For a large volume, check the allowance with `workflows-reputation-get` before the switch.

## After the switch

Watch the first sends. Read a few statuses from the user's code, and, for a PostHog template, look at its **Sends** and **Metrics** tabs. Remove the old provider's code for that email only when the user is happy with it.
