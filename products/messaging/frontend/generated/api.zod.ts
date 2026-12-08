/**
 * Auto-generated Zod validation schemas from the Django backend OpenAPI schema.
 * To modify these schemas, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

/**
 * Send one transactional email to one recipient. Name a template made transactional in `template_id`, and `message_data` fills its `{{ variables.* }}` placeholders. Or send content your code rendered with a `template_key`, a `subject` and `html` or `text`: PostHog sends it as is, and its metrics and run history group under the key. Transactional emails skip opt-outs and frequency caps. Send an `Idempotency-Key` header to retry safely without sending the email twice. Needs the `transactional_email:write` scope. A key with `hog_flow:write` also works, but that scope reaches the rest of Workflows too.
 * @summary Send a transactional email
 */
export const messagingSendEmailCreateBodyTemplateKeyMax = 256

export const messagingSendEmailCreateBodyTemplateKeyRegExp = new RegExp('^[a-zA-Z0-9_-]+$')
export const messagingSendEmailCreateBodyDistinctIdMax = 400

export const messagingSendEmailCreateBodyReplyToMax = 10

export const messagingSendEmailCreateBodyCcTwoMax = 10

export const messagingSendEmailCreateBodyBccTwoMax = 10

export const messagingSendEmailCreateBodyAttachmentsItemSha256RegExp = new RegExp('^[0-9a-f]{64}$')
export const messagingSendEmailCreateBodyAttachmentsItemFilenameMax = 255

export const messagingSendEmailCreateBodyAttachmentsItemContentTypeMax = 78

export const messagingSendEmailCreateBodyAttachmentsItemContentIdMax = 78

export const messagingSendEmailCreateBodyAttachmentsMax = 10

export const messagingSendEmailCreateBodyFromMax = 1024

export const MessagingSendEmailCreateBody = /* @__PURE__ */ zod.object({
    to: zod.email().describe('Email address of the recipient.'),
    message_data: zod
        .record(zod.string(), zod.unknown())
        .optional()
        .describe(
            'Data for the template\'s Liquid placeholders, available as `variables`. For example `{\"reset_link\": \"https:\/\/...\"}` fills `{{ variables.reset_link }}`.'
        ),
    template_id: zod
        .uuid()
        .optional()
        .describe(
            'ID of the email template to send. The template must be made transactional first. Send either `template_id` or `template_key`.'
        ),
    template_key: zod
        .string()
        .max(messagingSendEmailCreateBodyTemplateKeyMax)
        .regex(messagingSendEmailCreateBodyTemplateKeyRegExp)
        .optional()
        .describe(
            'Names an email whose content your code rendered, such as `order-shipped`, so its metrics, logs and status group under it. Letters, numbers, hyphens (-) and underscores (_) only, at most 256 characters. Send it with `subject` and `html` or `text`. PostHog sends the content as is and never stores it as a template.'
        ),
    distinct_id: zod
        .string()
        .max(messagingSendEmailCreateBodyDistinctIdMax)
        .nullish()
        .describe(
            "Distinct ID the email's engagement events (sent, delivered, opened, clicked, bounced) are captured under. Defaults to the recipient's email address. The events join the person who has this ID, or start a new person when nobody has it. No events are captured when the project's engagement events setting is off, or when `tracking` or `capture_engagement` turns engagement off for a send with `template_key`. The template can't read the person's properties, so pass everything it needs in `message_data`."
        ),
    subject: zod.string().optional().describe('Subject of the email your code rendered.'),
    html: zod.string().optional().describe('HTML body of the email your code rendered, at most 5 MiB as UTF-8.'),
    text: zod
        .string()
        .optional()
        .describe(
            'Plain text body of the email your code rendered, at most 5 MiB as UTF-8. Without it, PostHog derives the text from `html`.'
        ),
    reply_to: zod
        .array(zod.email())
        .max(messagingSendEmailCreateBodyReplyToMax)
        .optional()
        .describe(
            "Addresses replies to the email your code rendered go to. The PostHog test sender ignores them and says so in the response's `warnings`."
        ),
    cc: zod
        .union([zod.email(), zod.array(zod.email()).max(messagingSendEmailCreateBodyCcTwoMax), zod.null()])
        .optional()
        .describe(
            "Addresses that get a visible copy of the email your code rendered: one address, or a list of up to 10. Each is a bare address such as `jane@example.com`, with no name. Doesn't apply to a send with `template_id`, which refuses any address here."
        ),
    bcc: zod
        .union([zod.email(), zod.array(zod.email()).max(messagingSendEmailCreateBodyBccTwoMax), zod.null()])
        .optional()
        .describe(
            "Addresses that get a hidden copy of the email your code rendered: one address, or a list of up to 10. Each is a bare address such as `jane@example.com`, with no name. Doesn't apply to a send with `template_id`, which refuses any address here."
        ),
    attachments: zod
        .array(
            zod.object({
                sha256: zod
                    .string()
                    .regex(messagingSendEmailCreateBodyAttachmentsItemSha256RegExp)
                    .describe(
                        'SHA-256 of a file uploaded through `POST \/api\/projects\/{project_id}\/messaging\/attachments\/uploads\/`, as 64 lowercase hex characters.'
                    ),
                filename: zod
                    .string()
                    .max(messagingSendEmailCreateBodyAttachmentsItemFilenameMax)
                    .describe(
                        'File name the recipient sees, such as `invoice.pdf`. No path and no line breaks. A file type mailbox providers block, such as `.exe`, is refused.'
                    ),
                content_type: zod
                    .string()
                    .max(messagingSendEmailCreateBodyAttachmentsItemContentTypeMax)
                    .optional()
                    .describe(
                        'MIME type of the file, such as `application\/pdf`, with any parameters, such as `text\/calendar; charset=utf-8; method=REQUEST`. Without it, the type follows from the file name. A `name` parameter is refused, because the file name comes from `filename`.'
                    ),
                content_id: zod
                    .string()
                    .max(messagingSendEmailCreateBodyAttachmentsItemContentIdMax)
                    .optional()
                    .describe(
                        'Content ID that the HTML body references as `cid:<content_id>` to show the file inline, such as `logo`. Without `<` or `>`.'
                    ),
            })
        )
        .max(messagingSendEmailCreateBodyAttachmentsMax)
        .nullish()
        .describe(
            "Files attached to the email your code rendered: up to 10, each uploaded first through `POST \/api\/projects\/{project_id}\/messaging\/attachments\/uploads\/` and named here by its SHA-256. The whole email can be at most 40 MB after Base64 encoding, about 29 MB of files. File types mailbox providers block, such as `.exe`, are refused. Doesn't apply to a send with `template_id`, which refuses any file here."
        ),
    capture_engagement: zod
        .boolean()
        .optional()
        .describe(
            "Deprecated: use `tracking.engagement`. Whether the engagement events (sent, delivered, opened, clicked, bounced) of the email your code rendered are captured as analytics events of the recipient. Defaults to true. A send with `tracking` can't also carry this field. A project whose admin turned engagement capture off captures nothing, whatever the send says."
        ),
    tracking: zod
        .union([
            zod.boolean(),
            zod.object({
                opens: zod
                    .boolean()
                    .optional()
                    .describe('Whether PostHog adds its open pixel to the email. Defaults to true.'),
                clicks: zod
                    .boolean()
                    .optional()
                    .describe(
                        "Whether the email's links go through a redirect that counts clicks. When omitted, follows the matched template's `click_tracking_enabled` setting (unless the send marks `sensitive: true` on a non-sensitive template), and otherwise defaults to false on sensitive emails and true on others. Pass `false` to keep links direct even if the matched template opted in. Needs `opens`. A link with `data-ph-no-track` keeps its own address."
                    ),
                engagement: zod
                    .boolean()
                    .optional()
                    .describe(
                        "Whether the email's engagement events (sent, delivered, opened, clicked, bounced) are captured as analytics events of the recipient. Defaults to true."
                    ),
            }),
        ])
        .optional()
        .describe(
            "What PostHog tracks for the email your code rendered. `true` tracks opens and clicks and captures engagement events. `false` turns off all of it, now and for any kind of tracking added later. An object sets each kind on its own, and a kind it leaves out keeps its default. Without `clicks`, PostHog follows the matched template's `click_tracking_enabled` setting (unless the send marks `sensitive: true` on a non-sensitive template), and otherwise tracks clicks only when the email is not sensitive. Pass `tracking: true` or `tracking: { clicks: true }` to opt a sensitive email into click tracking, or `tracking: { clicks: false }` to keep links direct even if its matched template opted in. Click tracking on a sensitive email, with the project's workflow link tagging on, can also put the workflow run tag on its links to the sender's domain without a query. A link with `data-ph-no-track` keeps its own address, so an app link still opens the app. Click tracking needs open tracking. A project whose admin turned engagement capture off captures nothing, whatever the send says. The object form needs a JSON body."
        ),
    headers: zod
        .record(zod.string(), zod.string())
        .nullish()
        .describe(
            "Extra headers for the email your code rendered, as an object of name and value: up to 8 of `In-Reply-To`, `References`, `List-Unsubscribe`, `List-Unsubscribe-Post`, `List-Id` and your own `X-` headers. `X-PostHog-` and `X-SES-` are reserved. A header PostHog sets itself keeps PostHog's value."
        ),
    tags: zod
        .record(zod.string(), zod.string())
        .nullish()
        .describe(
            'Tags for the email your code rendered, as an object of name and value, such as `{\"plan\": \"pro\"}`: up to 10, each a name of 1 to 64 and a value of 1 to 256 letters, numbers, `_` and `-`, with the name starting with a letter or digit. Needs a JSON body. PostHog adds them as `$email_tags` to the email\'s sent, delivered, opened, clicked and bounced events. Break down by one with `properties.$email_tags.plan`.'
        ),
    scheduled_at: zod.iso
        .datetime({ offset: true })
        .nullish()
        .describe(
            'When to send the email, as `YYYY-MM-DDThh:mm:ss.sss` followed by a UTC offset, such as `2026-11-20T09:00:00Z` or `2026-11-20T10:00:00+01:00`. Seconds and their fraction are optional. PostHog holds the email until then, at most 7 days after the request, and rounds a finer time up to the next millisecond. A time that has passed sends the email now. Leave it out or send null to send now. Send it once: a JSON body that repeats it keeps the last value, and a form body that repeats it gets a 400. Scheduling is on only in some projects so far, and a project without it refuses a time with a 400.'
        ),
    sensitive: zod
        .boolean()
        .optional()
        .describe(
            "Mark the email as sensitive when it carries login links, reset tokens, or codes. Sensitive emails leave the subject off engagement events, turn click tracking off by default (unless the matched sensitive template opted in or `tracking` enables clicks), record only the site address of a clicked link when click tracking is on, and keep the content out of logs. With click tracking and the project's workflow link tagging on, a link to the sender's domain without a query can also get the workflow run tag, so its clicks can count as sessions, and PostHog adds no run tag to a link with a query. Pass `tracking: { clicks: false }` to keep links direct even on a sensitive template that opted in. Defaults to the matched template's setting, or true when no template matches. It can't be false when the matched template is sensitive."
        ),
    from: zod
        .string()
        .max(messagingSendEmailCreateBodyFromMax)
        .optional()
        .describe(
            "Sender of the email your code rendered, as `security@example.com` or `Example <security@example.com>`, on a verified domain of the project. Without it, the email goes out from the project's default sender, or from its only verified sender when it has no default. A project with no verified sending domain can send from the PostHog test sender only when PostHog offers that sender to its organization, and then only to members of the organization. That sender ignores this field and says so in the response's `warnings`."
        ),
})

/**
 * Before sending an email with files, ask where to upload each one. Name each file by the SHA-256 of its bytes and its size. A file this project already uploaded answers `present` and needs no upload. Any other file answers `upload`: PUT its bytes to `url` with exactly the `headers` given and without your PostHog API key, before `url_expires_at`. Once every upload succeeded, send the email with the files' hashes in `attachments`. Needs the `transactional_email:write` scope.
 * @summary Prepare attachment uploads
 */
export const messagingAttachmentsUploadsCreateBodyFilesItemSha256RegExp = new RegExp('^[0-9a-f]{64}$')

export const messagingAttachmentsUploadsCreateBodyFilesMax = 10

export const MessagingAttachmentsUploadsCreateBody = /* @__PURE__ */ zod.object({
    files: zod
        .array(
            zod.object({
                sha256: zod
                    .string()
                    .regex(messagingAttachmentsUploadsCreateBodyFilesItemSha256RegExp)
                    .describe(
                        "SHA-256 of the file's bytes, as 64 lowercase hex characters. PostHog stores the file under it."
                    ),
                size: zod.number().min(1).describe('Size of the file in bytes.'),
            })
        )
        .min(1)
        .max(messagingAttachmentsUploadsCreateBodyFilesMax)
        .describe(
            'The files one email will carry: 1 to 10, at most 40 MB after Base64 encoding, about 29 MB of files for the whole email.'
        ),
})

/**
 * Opt one recipient out of topics, or back in, in one call. `all_marketing` applies first, then each topic in order, and the whole change is saved at once. The same change twice ends the same, but a retry that lands after a newer change undoes that change. Workflows sends skip a marketing topic the recipient opted out of. Needs a project secret API key with the `messaging_preference:write` scope, which cannot send email. A key with `hog_flow:write` also works, but that scope can send transactional email too.
 * @summary Set a recipient's topic preferences
 */
export const messagingPreferencesCreateBodyIdentifierMax = 512

export const MessagingPreferencesCreateBody = /* @__PURE__ */ zod.object({
    identifier: zod
        .string()
        .max(messagingPreferencesCreateBodyIdentifierMax)
        .describe(
            "The recipient's email address, exactly as Workflows sends to it. Matching is exact, so `Jane@example.com` and `jane@example.com` are two recipients."
        ),
    all_marketing: zod
        .boolean()
        .optional()
        .describe(
            '`false` opts the recipient out of every marketing topic. `true` lifts that opt-out. Applied before `topics`.'
        ),
    topics: zod
        .record(zod.string(), zod.boolean())
        .optional()
        .describe(
            'Topic key to `false` to opt the recipient out of that topic, or `true` to opt them back in. Opting back in to one marketing topic after an all-marketing opt-out lifts that opt-out, so `all_marketing` becomes `true`, and keeps the other marketing topics opted out. Topics you leave out keep their current choice.'
        ),
})

export const messagingCategoriesCreateBodyKeyMax = 64

export const messagingCategoriesCreateBodyNameMax = 128

export const MessagingCategoriesCreateBody = /* @__PURE__ */ zod.object({
    key: zod
        .string()
        .max(messagingCategoriesCreateBodyKeyMax)
        .describe(
            "Stable identifier for the category, unique within the project, for example `newsletter`. Opt-out lists and preference imports refer to categories by key. You can't change the key after creation."
        ),
    name: zod
        .string()
        .max(messagingCategoriesCreateBodyNameMax)
        .describe('Display name of the category, shown in the PostHog app.'),
    description: zod
        .string()
        .optional()
        .describe("Internal notes about which messages belong to this category. Recipients don't see it."),
    public_description: zod
        .string()
        .optional()
        .describe('Description that recipients see next to the category on the preferences page.'),
    category_type: zod
        .enum(['marketing', 'transactional'])
        .describe('\* `marketing` - Marketing\n\* `transactional` - Transactional')
        .optional()
        .describe(
            "`marketing` (the default): recipients can opt out of it, and sends skip recipients who did. `transactional`: for messages a recipient must get, such as receipts or password resets. Sends ignore opt-outs, and the category doesn't appear on the preferences page. Set `message_category_type` on a workflow message step to the type of its category.\n\n\* `marketing` - Marketing\n\* `transactional` - Transactional"
        ),
    deleted: zod
        .boolean()
        .optional()
        .describe("Set to true to archive the category. Archived categories don't appear in lists."),
})

export const messagingCategoriesUpdateBodyKeyMax = 64

export const messagingCategoriesUpdateBodyNameMax = 128

export const MessagingCategoriesUpdateBody = /* @__PURE__ */ zod.object({
    key: zod
        .string()
        .max(messagingCategoriesUpdateBodyKeyMax)
        .describe(
            "Stable identifier for the category, unique within the project, for example `newsletter`. Opt-out lists and preference imports refer to categories by key. You can't change the key after creation."
        ),
    name: zod
        .string()
        .max(messagingCategoriesUpdateBodyNameMax)
        .describe('Display name of the category, shown in the PostHog app.'),
    description: zod
        .string()
        .optional()
        .describe("Internal notes about which messages belong to this category. Recipients don't see it."),
    public_description: zod
        .string()
        .optional()
        .describe('Description that recipients see next to the category on the preferences page.'),
    category_type: zod
        .enum(['marketing', 'transactional'])
        .describe('\* `marketing` - Marketing\n\* `transactional` - Transactional')
        .optional()
        .describe(
            "`marketing` (the default): recipients can opt out of it, and sends skip recipients who did. `transactional`: for messages a recipient must get, such as receipts or password resets. Sends ignore opt-outs, and the category doesn't appear on the preferences page. Set `message_category_type` on a workflow message step to the type of its category.\n\n\* `marketing` - Marketing\n\* `transactional` - Transactional"
        ),
    deleted: zod
        .boolean()
        .optional()
        .describe("Set to true to archive the category. Archived categories don't appear in lists."),
})

export const messagingCategoriesPartialUpdateBodyKeyMax = 64

export const messagingCategoriesPartialUpdateBodyNameMax = 128

export const MessagingCategoriesPartialUpdateBody = /* @__PURE__ */ zod.object({
    key: zod
        .string()
        .max(messagingCategoriesPartialUpdateBodyKeyMax)
        .optional()
        .describe(
            "Stable identifier for the category, unique within the project, for example `newsletter`. Opt-out lists and preference imports refer to categories by key. You can't change the key after creation."
        ),
    name: zod
        .string()
        .max(messagingCategoriesPartialUpdateBodyNameMax)
        .optional()
        .describe('Display name of the category, shown in the PostHog app.'),
    description: zod
        .string()
        .optional()
        .describe("Internal notes about which messages belong to this category. Recipients don't see it."),
    public_description: zod
        .string()
        .optional()
        .describe('Description that recipients see next to the category on the preferences page.'),
    category_type: zod
        .enum(['marketing', 'transactional'])
        .describe('\* `marketing` - Marketing\n\* `transactional` - Transactional')
        .optional()
        .describe(
            "`marketing` (the default): recipients can opt out of it, and sends skip recipients who did. `transactional`: for messages a recipient must get, such as receipts or password resets. Sends ignore opt-outs, and the category doesn't appear on the preferences page. Set `message_category_type` on a workflow message step to the type of its category.\n\n\* `marketing` - Marketing\n\* `transactional` - Transactional"
        ),
    deleted: zod
        .boolean()
        .optional()
        .describe("Set to true to archive the category. Archived categories don't appear in lists."),
})

/**
 * Import subscription topics and globally unsubscribed users from Customer.io API.
 * Persists the App API key in Integration(kind="customerio-app").
 * If no app_api_key is provided, reuses the stored Integration key.
 */
export const messagingCategoriesImportFromCustomerioCreateBodyKeyMax = 64

export const messagingCategoriesImportFromCustomerioCreateBodyNameMax = 128

export const MessagingCategoriesImportFromCustomerioCreateBody = /* @__PURE__ */ zod.object({
    key: zod
        .string()
        .max(messagingCategoriesImportFromCustomerioCreateBodyKeyMax)
        .describe(
            "Stable identifier for the category, unique within the project, for example `newsletter`. Opt-out lists and preference imports refer to categories by key. You can't change the key after creation."
        ),
    name: zod
        .string()
        .max(messagingCategoriesImportFromCustomerioCreateBodyNameMax)
        .describe('Display name of the category, shown in the PostHog app.'),
    description: zod
        .string()
        .optional()
        .describe("Internal notes about which messages belong to this category. Recipients don't see it."),
    public_description: zod
        .string()
        .optional()
        .describe('Description that recipients see next to the category on the preferences page.'),
    category_type: zod
        .enum(['marketing', 'transactional'])
        .describe('\* `marketing` - Marketing\n\* `transactional` - Transactional')
        .optional()
        .describe(
            "`marketing` (the default): recipients can opt out of it, and sends skip recipients who did. `transactional`: for messages a recipient must get, such as receipts or password resets. Sends ignore opt-outs, and the category doesn't appear on the preferences page. Set `message_category_type` on a workflow message step to the type of its category.\n\n\* `marketing` - Marketing\n\* `transactional` - Transactional"
        ),
    deleted: zod
        .boolean()
        .optional()
        .describe("Set to true to archive the category. Archived categories don't appear in lists."),
})

/**
 * Import customer preferences from CSV file
 * Expected CSV columns: id, email, unsubscribed, cio_subscription_preferences
 */
export const messagingCategoriesImportPreferencesCsvCreateBodyKeyMax = 64

export const messagingCategoriesImportPreferencesCsvCreateBodyNameMax = 128

export const MessagingCategoriesImportPreferencesCsvCreateBody = /* @__PURE__ */ zod.object({
    key: zod
        .string()
        .max(messagingCategoriesImportPreferencesCsvCreateBodyKeyMax)
        .describe(
            "Stable identifier for the category, unique within the project, for example `newsletter`. Opt-out lists and preference imports refer to categories by key. You can't change the key after creation."
        ),
    name: zod
        .string()
        .max(messagingCategoriesImportPreferencesCsvCreateBodyNameMax)
        .describe('Display name of the category, shown in the PostHog app.'),
    description: zod
        .string()
        .optional()
        .describe("Internal notes about which messages belong to this category. Recipients don't see it."),
    public_description: zod
        .string()
        .optional()
        .describe('Description that recipients see next to the category on the preferences page.'),
    category_type: zod
        .enum(['marketing', 'transactional'])
        .describe('\* `marketing` - Marketing\n\* `transactional` - Transactional')
        .optional()
        .describe(
            "`marketing` (the default): recipients can opt out of it, and sends skip recipients who did. `transactional`: for messages a recipient must get, such as receipts or password resets. Sends ignore opt-outs, and the category doesn't appear on the preferences page. Set `message_category_type` on a workflow message step to the type of its category.\n\n\* `marketing` - Marketing\n\* `transactional` - Transactional"
        ),
    deleted: zod
        .boolean()
        .optional()
        .describe("Set to true to archive the category. Archived categories don't appear in lists."),
})

/**
 * Save Customer.io Track API credentials and/or toggle outbound sync.
 *
 * Accepts:
 *   - site_id (optional): set on first creation only
 *   - api_key (optional): set on first creation only
 *   - region (optional): "us" or "eu", set on first creation only
 *   - track_enabled (required): enable or disable outbound sync
 */
export const messagingCategoriesSaveTrackConfigCreateBodyKeyMax = 64

export const messagingCategoriesSaveTrackConfigCreateBodyNameMax = 128

export const MessagingCategoriesSaveTrackConfigCreateBody = /* @__PURE__ */ zod.object({
    key: zod
        .string()
        .max(messagingCategoriesSaveTrackConfigCreateBodyKeyMax)
        .describe(
            "Stable identifier for the category, unique within the project, for example `newsletter`. Opt-out lists and preference imports refer to categories by key. You can't change the key after creation."
        ),
    name: zod
        .string()
        .max(messagingCategoriesSaveTrackConfigCreateBodyNameMax)
        .describe('Display name of the category, shown in the PostHog app.'),
    description: zod
        .string()
        .optional()
        .describe("Internal notes about which messages belong to this category. Recipients don't see it."),
    public_description: zod
        .string()
        .optional()
        .describe('Description that recipients see next to the category on the preferences page.'),
    category_type: zod
        .enum(['marketing', 'transactional'])
        .describe('\* `marketing` - Marketing\n\* `transactional` - Transactional')
        .optional()
        .describe(
            "`marketing` (the default): recipients can opt out of it, and sends skip recipients who did. `transactional`: for messages a recipient must get, such as receipts or password resets. Sends ignore opt-outs, and the category doesn't appear on the preferences page. Set `message_category_type` on a workflow message step to the type of its category.\n\n\* `marketing` - Marketing\n\* `transactional` - Transactional"
        ),
    deleted: zod
        .boolean()
        .optional()
        .describe("Set to true to archive the category. Archived categories don't appear in lists."),
})

/**
 * Save webhook signing secret and/or toggle the Customer.io webhook sync.
 *
 * Accepts:
 *   - webhook_signing_secret (optional): set on first creation only
 *   - webhook_enabled (required): enable or disable the webhook
 */
export const messagingCategoriesSaveWebhookConfigCreateBodyKeyMax = 64

export const messagingCategoriesSaveWebhookConfigCreateBodyNameMax = 128

export const MessagingCategoriesSaveWebhookConfigCreateBody = /* @__PURE__ */ zod.object({
    key: zod
        .string()
        .max(messagingCategoriesSaveWebhookConfigCreateBodyKeyMax)
        .describe(
            "Stable identifier for the category, unique within the project, for example `newsletter`. Opt-out lists and preference imports refer to categories by key. You can't change the key after creation."
        ),
    name: zod
        .string()
        .max(messagingCategoriesSaveWebhookConfigCreateBodyNameMax)
        .describe('Display name of the category, shown in the PostHog app.'),
    description: zod
        .string()
        .optional()
        .describe("Internal notes about which messages belong to this category. Recipients don't see it."),
    public_description: zod
        .string()
        .optional()
        .describe('Description that recipients see next to the category on the preferences page.'),
    category_type: zod
        .enum(['marketing', 'transactional'])
        .describe('\* `marketing` - Marketing\n\* `transactional` - Transactional')
        .optional()
        .describe(
            "`marketing` (the default): recipients can opt out of it, and sends skip recipients who did. `transactional`: for messages a recipient must get, such as receipts or password resets. Sends ignore opt-outs, and the category doesn't appear on the preferences page. Set `message_category_type` on a workflow message step to the type of its category.\n\n\* `marketing` - Marketing\n\* `transactional` - Transactional"
        ),
    deleted: zod
        .boolean()
        .optional()
        .describe("Set to true to archive the category. Archived categories don't appear in lists."),
})

/**
 * Manually add a recipient to the opt-out list for a specific category or all marketing messages.
 * @summary Manually add a recipient to the opt-out list
 */
export const messagingPreferencesAddOptOutCreateBodyIdentifierMax = 512

export const MessagingPreferencesAddOptOutCreateBody = /* @__PURE__ */ zod.object({
    identifier: zod
        .string()
        .max(messagingPreferencesAddOptOutCreateBodyIdentifierMax)
        .describe('The recipient identifier to opt out (e.g. email address).'),
    category_key: zod
        .string()
        .optional()
        .describe('Optional message category key. If omitted, the recipient is opted out of all marketing messages.'),
})

/**
 * Opt every recipient in the list out of the category named on their entry, or a default category.
 * @summary Add multiple recipients to the opt-out list
 */
export const messagingPreferencesBulkAddOptOutsCreateBodyOptOutsItemIdentifierMax = 512

export const MessagingPreferencesBulkAddOptOutsCreateBody = /* @__PURE__ */ zod.object({
    opt_outs: zod
        .array(
            zod.object({
                identifier: zod
                    .string()
                    .max(messagingPreferencesBulkAddOptOutsCreateBodyOptOutsItemIdentifierMax)
                    .describe('The recipient identifier to opt out (e.g. email address).'),
                category_key: zod
                    .string()
                    .optional()
                    .describe('Message category key for this recipient. Overrides the request-level category_key.'),
            })
        )
        .describe('Recipients to opt out, at most 1000 per request.'),
    category_key: zod
        .string()
        .optional()
        .describe(
            'Message category key applied to entries without their own. If omitted, recipients are opted out of all marketing messages.'
        ),
})

/**
 * Generate an unsubscribe link for the current user's email address
 * @summary Generate a preferences page link for a recipient
 */
export const messagingPreferencesGenerateLinkCreateBodyRecipientMax = 512

export const MessagingPreferencesGenerateLinkCreateBody = /* @__PURE__ */ zod.object({
    recipient: zod
        .string()
        .max(messagingPreferencesGenerateLinkCreateBodyRecipientMax)
        .optional()
        .describe("Recipient to generate the link for. Defaults to the requesting user's own email address."),
})

/**
 * Opt a recipient back in to a specific category, or to all marketing messages.
 * @summary Remove a recipient from the opt-out list
 */
export const messagingPreferencesRemoveOptOutCreateBodyIdentifierMax = 512

export const MessagingPreferencesRemoveOptOutCreateBody = /* @__PURE__ */ zod.object({
    identifier: zod
        .string()
        .max(messagingPreferencesRemoveOptOutCreateBodyIdentifierMax)
        .describe('The recipient identifier to opt back in (e.g. email address).'),
    category_key: zod
        .string()
        .optional()
        .describe(
            'Optional message category key. If omitted, the recipient is opted back in to all marketing messages.'
        ),
})

/**
 * Background imports from other messaging tools, such as Customer.io, Resend, SendGrid, Mailgun and Mailchimp
 * suppressions and unsubscribes.
 *
 * A run executes outside the request, so a long provider list does not time out. Poll a run to show its progress.
 * @summary Start a background import from another messaging tool
 */
export const messagingProviderImportsCreateBodyStepsItemMax = 64

export const messagingProviderImportsCreateBodyApiKeyMax = 512

export const messagingProviderImportsCreateBodySettingsMaxOne = 64

export const MessagingProviderImportsCreateBody = /* @__PURE__ */ zod.object({
    provider: zod
        .enum(['customerio', 'resend', 'postmark', 'sendgrid', 'mailgun', 'mailchimp', 'loops'])
        .describe(
            '\* `customerio` - Customer.io\n\* `resend` - Resend\n\* `postmark` - Postmark\n\* `sendgrid` - SendGrid\n\* `mailgun` - Mailgun\n\* `mailchimp` - Mailchimp\n\* `loops` - Loops'
        )
        .describe(
            'The provider to import from.\n\n\* `customerio` - Customer.io\n\* `resend` - Resend\n\* `postmark` - Postmark\n\* `sendgrid` - SendGrid\n\* `mailgun` - Mailgun\n\* `mailchimp` - Mailchimp\n\* `loops` - Loops'
        ),
    steps: zod
        .array(zod.string().max(messagingProviderImportsCreateBodyStepsItemMax))
        .min(1)
        .describe(
            "Keys of the steps to run, from the `providers` endpoint. They run in the provider's order, whatever order you send."
        ),
    api_key: zod
        .string()
        .max(messagingProviderImportsCreateBodyApiKeyMax)
        .optional()
        .describe(
            "The provider's API key. For Customer.io, an App API key: leave it out to reuse the stored key. For Resend, a full access key. For Postmark, a server token or the account token. For SendGrid, a key with read access to the selected steps. For Mailgun, an account key that can read suppressions. For Mailchimp, a Marketing API key ending in its data center, such as -us21. For Loops, an API key. PostHog deletes a Resend, Postmark, SendGrid, Mailgun, Mailchimp or Loops key when the run ends, so send it every time."
        ),
    settings: zod
        .record(zod.string(), zod.string().max(messagingProviderImportsCreateBodySettingsMaxOne))
        .optional()
        .describe(
            "Values for the provider's `settings`, by setting key, from the `providers` endpoint. A setting with a null `default` is required, such as Mailgun's `region`."
        ),
})

/**
 * Background imports from other messaging tools, such as Customer.io, Resend, SendGrid, Mailgun and Mailchimp
 * suppressions and unsubscribes.
 *
 * A run executes outside the request, so a long provider list does not time out. Poll a run to show its progress.
 * @summary Check which sending domains an import would add
 */
export const messagingProviderImportsDomainSetupCheckCreateBodyApiKeyMax = 512

export const messagingProviderImportsDomainSetupCheckCreateBodySettingsMaxOne = 64

export const MessagingProviderImportsDomainSetupCheckCreateBody = /* @__PURE__ */ zod.object({
    provider: zod
        .enum(['customerio', 'resend', 'postmark', 'sendgrid', 'mailgun', 'mailchimp', 'loops'])
        .describe(
            '\* `customerio` - Customer.io\n\* `resend` - Resend\n\* `postmark` - Postmark\n\* `sendgrid` - SendGrid\n\* `mailgun` - Mailgun\n\* `mailchimp` - Mailchimp\n\* `loops` - Loops'
        )
        .describe(
            'The provider to import from.\n\n\* `customerio` - Customer.io\n\* `resend` - Resend\n\* `postmark` - Postmark\n\* `sendgrid` - SendGrid\n\* `mailgun` - Mailgun\n\* `mailchimp` - Mailchimp\n\* `loops` - Loops'
        ),
    api_key: zod
        .string()
        .max(messagingProviderImportsDomainSetupCheckCreateBodyApiKeyMax)
        .describe("The provider's API key, the same one you'd start the import with. It isn't stored."),
    settings: zod
        .record(zod.string(), zod.string().max(messagingProviderImportsDomainSetupCheckCreateBodySettingsMaxOne))
        .optional()
        .describe("The same `settings` you'd start the import with, such as Mailgun's `region`."),
})

/**
 * Send a Supabase project's auth emails through transactional email templates.
 * @summary Update the Supabase auth email settings
 */
export const messagingSupabaseAuthEmailsSettingsPartialUpdateBodySupabaseUrlMax = 200

export const messagingSupabaseAuthEmailsSettingsPartialUpdateBodyHookSecretMax = 500

export const MessagingSupabaseAuthEmailsSettingsPartialUpdateBody = /* @__PURE__ */ zod.object({
    supabase_url: zod
        .string()
        .max(messagingSupabaseAuthEmailsSettingsPartialUpdateBodySupabaseUrlMax)
        .optional()
        .describe(
            "The Supabase project URL, such as https:\/\/abcdefgh.supabase.co, from the project's API settings in the Supabase dashboard. It must use https."
        ),
    hook_secret: zod
        .string()
        .max(messagingSupabaseAuthEmailsSettingsPartialUpdateBodyHookSecretMax)
        .optional()
        .describe(
            'The Send Email Hook secret, starting with v1,whsec_. Supabase generates it under Authentication, Hooks, Send Email hook. Leave it out to keep the stored secret.'
        ),
    templates: zod
        .record(zod.string(), zod.uuid())
        .optional()
        .describe(
            'Supabase email action type to the id of the email template that sends it. Each template must be transactional and marked sensitive. This replaces the whole mapping: include every type to keep, and leave a type out to unmap it. A core auth email with no template fails in Supabase, and a notification with no template is skipped. Valid action types: signup, invite, magiclink, email, recovery, email_change, reauthentication, password_changed_notification, email_changed_notification, phone_changed_notification, identity_linked_notification, identity_unlinked_notification, mfa_factor_enrolled_notification, mfa_factor_unenrolled_notification.'
        ),
})

/**
 * Manually suppress an email address so no workflow sends to it.
 * @summary Manually add an email address to the suppression list
 */
export const messagingSuppressionsAddSuppressionCreateBodyIdentifierMax = 512

export const MessagingSuppressionsAddSuppressionCreateBody = /* @__PURE__ */ zod.object({
    identifier: zod
        .string()
        .max(messagingSuppressionsAddSuppressionCreateBodyIdentifierMax)
        .describe('The email address to suppress. Will not receive any messages until removed.'),
})

/**
 * Suppress every address in the list. An address that already has an entry keeps it, and a `bounce` also makes that entry block transactional email. Repeating a call is safe.
 * @summary Add multiple email addresses to the suppression list
 */
export const messagingSuppressionsBulkAddSuppressionsCreateBodySuppressionsItemIdentifierMax = 512

export const messagingSuppressionsBulkAddSuppressionsCreateBodySuppressionsItemReasonDefault = `manual`

export const MessagingSuppressionsBulkAddSuppressionsCreateBody = /* @__PURE__ */ zod.object({
    suppressions: zod
        .array(
            zod.object({
                identifier: zod
                    .string()
                    .max(messagingSuppressionsBulkAddSuppressionsCreateBodySuppressionsItemIdentifierMax)
                    .describe('The email address to suppress. Matched case-insensitively.'),
                reason: zod
                    .enum(['bounce', 'complaint', 'manual'])
                    .describe('\* `bounce` - Bounce\n\* `complaint` - Complaint\n\* `manual` - Manual')
                    .default(messagingSuppressionsBulkAddSuppressionsCreateBodySuppressionsItemReasonDefault)
                    .describe(
                        "Why the address is suppressed. `bounce` blocks every email, transactional included, because the address can't receive mail. `complaint` (the recipient reported spam) and `manual` block marketing email only. Defaults to `manual`.\n\n\* `bounce` - Bounce\n\* `complaint` - Complaint\n\* `manual` - Manual"
                    ),
            })
        )
        .describe('Addresses to suppress, at most 1000 per request.'),
})

/**
 * Remove up to 100 addresses from the suppression list so they can receive messages again.
 * @summary Remove several email addresses from the suppression list
 */
export const messagingSuppressionsBulkRemoveSuppressionsCreateBodyIdentifiersItemMax = 512

export const messagingSuppressionsBulkRemoveSuppressionsCreateBodyIdentifiersMax = 100

export const messagingSuppressionsBulkRemoveSuppressionsCreateBodyConfirmComplaintsDefault = false

export const MessagingSuppressionsBulkRemoveSuppressionsCreateBody = /* @__PURE__ */ zod.object({
    identifiers: zod
        .array(zod.string().max(messagingSuppressionsBulkRemoveSuppressionsCreateBodyIdentifiersItemMax))
        .min(1)
        .max(messagingSuppressionsBulkRemoveSuppressionsCreateBodyIdentifiersMax)
        .describe('The email addresses to remove, at most 100 per request.'),
    confirm_complaints: zod
        .boolean()
        .default(messagingSuppressionsBulkRemoveSuppressionsCreateBodyConfirmComplaintsDefault)
        .describe(
            'Set to true to remove addresses that are suppressed because the recipient reported a message as spam. Mailing them again can hurt your sender reputation. Without it, a request that includes one removes nothing and returns 400.'
        ),
})

/**
 * Remove an address from the suppression list so it can receive messages again.
 * @summary Remove an email address from the suppression list
 */
export const messagingSuppressionsRemoveSuppressionCreateBodyIdentifierMax = 512

export const messagingSuppressionsRemoveSuppressionCreateBodyConfirmComplaintsDefault = false

export const MessagingSuppressionsRemoveSuppressionCreateBody = /* @__PURE__ */ zod.object({
    identifier: zod
        .string()
        .max(messagingSuppressionsRemoveSuppressionCreateBodyIdentifierMax)
        .describe('The email address to remove.'),
    confirm_complaints: zod
        .boolean()
        .default(messagingSuppressionsRemoveSuppressionCreateBodyConfirmComplaintsDefault)
        .describe(
            'Set to true to remove addresses that are suppressed because the recipient reported a message as spam. Mailing them again can hurt your sender reputation. Without it, a request that includes one removes nothing and returns 400.'
        ),
})

export const messagingTemplatesCreateBodyNameMax = 400

export const messagingTemplatesCreateBodyTagsItemMax = 255

export const messagingTemplatesCreateBodyTagsMax = 10

export const messagingTemplatesCreateBodyContentOneTemplatingDefault = `liquid`
export const messagingTemplatesCreateBodyContentOneEmailOneFromOneEmailMax = 254

export const messagingTemplatesCreateBodyContentOnePushOneTitleMax = 1000

export const messagingTemplatesCreateBodyContentOnePushOneBodyMax = 4000

export const messagingTemplatesCreateBodyContentOnePushOneImageMax = 2000

export const messagingTemplatesCreateBodyContentOnePushOneLinkMax = 2000

export const messagingTemplatesCreateBodyContentOnePushOneChannelsMax = 20

export const messagingTemplatesCreateBodyContentOnePushOneDataMaxOne = 4000

export const messagingTemplatesCreateBodyTypeMax = 24

export const messagingTemplatesCreateBodyDraftContentOneTemplatingDefault = `liquid`
export const messagingTemplatesCreateBodyDraftContentOneEmailOneFromOneEmailMax = 254

export const messagingTemplatesCreateBodyDraftContentOnePushOneTitleMax = 1000

export const messagingTemplatesCreateBodyDraftContentOnePushOneBodyMax = 4000

export const messagingTemplatesCreateBodyDraftContentOnePushOneImageMax = 2000

export const messagingTemplatesCreateBodyDraftContentOnePushOneLinkMax = 2000

export const messagingTemplatesCreateBodyDraftContentOnePushOneChannelsMax = 20

export const messagingTemplatesCreateBodyDraftContentOnePushOneDataMaxOne = 4000

export const MessagingTemplatesCreateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(messagingTemplatesCreateBodyNameMax)
        .describe('Human-readable template name shown in the library.'),
    description: zod.string().optional().describe('What the template is for and when to use it.'),
    tags: zod
        .array(zod.string().max(messagingTemplatesCreateBodyTagsItemMax))
        .max(messagingTemplatesCreateBodyTagsMax)
        .optional()
        .describe(
            'Tags for organizing templates, for example by team or use case. Tags are shared with the rest of the project. Omit to keep the current tags, send an empty list to remove them all.'
        ),
    content: zod
        .object({
            templating: zod
                .enum(['liquid'])
                .describe('\* `liquid` - liquid')
                .default(messagingTemplatesCreateBodyContentOneTemplatingDefault)
                .describe(
                    "Templating language for the email content. Always 'liquid' — Liquid tags pass through verbatim.\n\n\* `liquid` - liquid"
                ),
            email: zod
                .union([
                    zod.object({
                        subject: zod
                            .string()
                            .optional()
                            .describe(
                                'Email subject line. Supports Liquid templating. Required in `content` for email-type templates. A `draft_content` may leave it blank until it is published.'
                            ),
                        text: zod
                            .string()
                            .optional()
                            .describe(
                                "Plain-text fallback body for clients that can't render the email. Written from the design's emailDocument when html is left out, unless the document sets attrs.ownPlainText to true."
                            ),
                        preheader: zod
                            .string()
                            .optional()
                            .describe(
                                'Preview text that most inboxes show after the subject. Supports Liquid templating.'
                            ),
                        html: zod
                            .string()
                            .optional()
                            .describe(
                                "Rendered email body — derived from the design at save time. The visual editor's save path supplies it directly; omit it otherwise."
                            ),
                        design: zod
                            .object({
                                emailDocument: zod
                                    .object({
                                        doc: zod
                                            .object({
                                                type: zod.enum(['doc']).optional(),
                                                attrs: zod.record(zod.string(), zod.unknown()).optional(),
                                                content: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                                            })
                                            .describe(
                                                'A TipTap document: {\"type\": \"doc\", \"attrs\": {\"page\": {...}}, \"content\": [blocks]}. After an old-editor edit it can hold only {attrs: {ownPlainText: true}}, which is sent back as it is.'
                                            ),
                                        version: zod.number().optional().describe('Set by the server.'),
                                        html: zod
                                            .string()
                                            .optional()
                                            .describe('Set by the server: the html the document rendered.'),
                                    })
                                    .optional()
                                    .describe(
                                        "The email editor's document. To write an email, send only {doc} here and leave out html: the server renders html and text and fills in the rest of the design."
                                    ),
                                body: zod
                                    .record(zod.string(), zod.unknown())
                                    .optional()
                                    .describe(
                                        "The old editor's design, which the server writes next to the document. Leave it out."
                                    ),
                            })
                            .optional()
                            .describe(
                                "The email editor's state. To write an email, send {emailDocument: {doc}}, where doc is the editor's document (blocks and styles in the designing-email-templates skill), and leave out html: the server renders html and text from the document and fills in the rest of the design. A design the old editor saved, without emailDocument, is still accepted and rendered."
                            ),
                        from: zod
                            .object({
                                email: zod
                                    .string()
                                    .max(messagingTemplatesCreateBodyContentOneEmailOneFromOneEmailMax)
                                    .optional()
                                    .describe(
                                        "Address to send from instead of the sender's own. Must be on the sender's verified domain. Supports Liquid templating. Leave out or empty to use the sender's address."
                                    ),
                                name: zod
                                    .string()
                                    .optional()
                                    .describe(
                                        "Sender name shown in the inbox instead of the sender's own. Supports Liquid templating. Leave out or empty to use the sender's name."
                                    ),
                                integrationId: zod
                                    .number()
                                    .describe(
                                        "ID of the project's email sender integration that sends this email. Transactional sends need a verified sender."
                                    ),
                            })
                            .optional()
                            .describe(
                                'The sender a transactional template sends from. A template made transactional without one gets the sender it was made transactional with.'
                            ),
                        replyTo: zod
                            .string()
                            .optional()
                            .describe(
                                "Reply-to address for a transactional template. Separate several addresses with commas. Supports Liquid templating. Leave empty to use the sender's default reply-to."
                            ),
                    }),
                    zod.null(),
                ])
                .optional()
                .describe('Email message content. Replaced as a whole on update — send the complete object.'),
            push: zod
                .union([
                    zod.object({
                        title: zod
                            .string()
                            .max(messagingTemplatesCreateBodyContentOnePushOneTitleMax)
                            .optional()
                            .describe(
                                'Notification title. Supports Liquid templating, such as {{ variables.name }}. Required in `content` for push-type templates.'
                            ),
                        body: zod
                            .string()
                            .max(messagingTemplatesCreateBodyContentOnePushOneBodyMax)
                            .optional()
                            .describe(
                                'Notification body text. Supports Liquid templating. Required in `content` for push-type templates.'
                            ),
                        image: zod
                            .string()
                            .max(messagingTemplatesCreateBodyContentOnePushOneImageMax)
                            .optional()
                            .describe('URL of an image to show in the notification. Supports Liquid templating.'),
                        link: zod
                            .string()
                            .max(messagingTemplatesCreateBodyContentOnePushOneLinkMax)
                            .optional()
                            .describe(
                                'Where a tap should take the person, such as myapp:\/\/orders\/123 or a web URL. Sent to the app as the \"link\" key in the custom data. Supports Liquid templating.'
                            ),
                        channels: zod
                            .array(zod.number())
                            .max(messagingTemplatesCreateBodyContentOnePushOneChannelsMax)
                            .optional()
                            .describe(
                                "IDs of the project's Firebase and APNs integrations to send through. Each person gets the notification on every device they registered with one of these apps."
                            ),
                        data: zod
                            .record(
                                zod.string(),
                                zod.string().max(messagingTemplatesCreateBodyContentOnePushOneDataMaxOne)
                            )
                            .optional()
                            .describe(
                                'Custom key-value data delivered to the app. Values are strings and support Liquid templating.'
                            ),
                    }),
                    zod.null(),
                ])
                .optional()
                .describe(
                    'Push notification content, for push-type templates. Replaced as a whole on update — send the complete object.'
                ),
        })
        .optional()
        .describe('Template content keyed by channel. Replaced as a whole on update, not merged.'),
    type: zod
        .string()
        .max(messagingTemplatesCreateBodyTypeMax)
        .optional()
        .describe("Message channel of the template: 'email' (the default) or 'push'."),
    message_category: zod
        .uuid()
        .nullish()
        .describe('Message category ID to file the template under. Must belong to the same project.'),
    deleted: zod.boolean().optional().describe('Soft-delete flag. Set true to remove the template from the library.'),
    sensitive: zod
        .boolean()
        .optional()
        .describe(
            "For emails that carry login codes, reset links or other secrets. PostHog keeps no copy of each sent email's body or filled-in subject, turns click tracking off by default, and records only the site address when click tracking is on. With click tracking and the project's workflow link tagging on, a link to the sender's domain without a query can also get the workflow run tag, so its clicks can count as sessions. PostHog adds no run tag to a link with a query. Can change at any time."
        ),
    click_tracking_enabled: zod
        .boolean()
        .nullish()
        .describe(
            'Whether links in emails sent from this template are rewritten to count clicks. Null uses the default: off when `sensitive` is true, on when `sensitive` is false. Set true to opt a sensitive template into click tracking, or false to turn click tracking off. Changing `sensitive` resets this to null unless `click_tracking_enabled` is sent in the same request.'
        ),
    draft_content: zod
        .union([
            zod.object({
                templating: zod
                    .enum(['liquid'])
                    .describe('\* `liquid` - liquid')
                    .default(messagingTemplatesCreateBodyDraftContentOneTemplatingDefault)
                    .describe(
                        "Templating language for the email content. Always 'liquid' — Liquid tags pass through verbatim.\n\n\* `liquid` - liquid"
                    ),
                email: zod
                    .union([
                        zod.object({
                            subject: zod
                                .string()
                                .optional()
                                .describe(
                                    'Email subject line. Supports Liquid templating. Required in `content` for email-type templates. A `draft_content` may leave it blank until it is published.'
                                ),
                            text: zod
                                .string()
                                .optional()
                                .describe(
                                    "Plain-text fallback body for clients that can't render the email. Written from the design's emailDocument when html is left out, unless the document sets attrs.ownPlainText to true."
                                ),
                            preheader: zod
                                .string()
                                .optional()
                                .describe(
                                    'Preview text that most inboxes show after the subject. Supports Liquid templating.'
                                ),
                            html: zod
                                .string()
                                .optional()
                                .describe(
                                    "Rendered email body — derived from the design at save time. The visual editor's save path supplies it directly; omit it otherwise."
                                ),
                            design: zod
                                .object({
                                    emailDocument: zod
                                        .object({
                                            doc: zod
                                                .object({
                                                    type: zod.enum(['doc']).optional(),
                                                    attrs: zod.record(zod.string(), zod.unknown()).optional(),
                                                    content: zod
                                                        .array(zod.record(zod.string(), zod.unknown()))
                                                        .optional(),
                                                })
                                                .describe(
                                                    'A TipTap document: {\"type\": \"doc\", \"attrs\": {\"page\": {...}}, \"content\": [blocks]}. After an old-editor edit it can hold only {attrs: {ownPlainText: true}}, which is sent back as it is.'
                                                ),
                                            version: zod.number().optional().describe('Set by the server.'),
                                            html: zod
                                                .string()
                                                .optional()
                                                .describe('Set by the server: the html the document rendered.'),
                                        })
                                        .optional()
                                        .describe(
                                            "The email editor's document. To write an email, send only {doc} here and leave out html: the server renders html and text and fills in the rest of the design."
                                        ),
                                    body: zod
                                        .record(zod.string(), zod.unknown())
                                        .optional()
                                        .describe(
                                            "The old editor's design, which the server writes next to the document. Leave it out."
                                        ),
                                })
                                .optional()
                                .describe(
                                    "The email editor's state. To write an email, send {emailDocument: {doc}}, where doc is the editor's document (blocks and styles in the designing-email-templates skill), and leave out html: the server renders html and text from the document and fills in the rest of the design. A design the old editor saved, without emailDocument, is still accepted and rendered."
                                ),
                            from: zod
                                .object({
                                    email: zod
                                        .string()
                                        .max(messagingTemplatesCreateBodyDraftContentOneEmailOneFromOneEmailMax)
                                        .optional()
                                        .describe(
                                            "Address to send from instead of the sender's own. Must be on the sender's verified domain. Supports Liquid templating. Leave out or empty to use the sender's address."
                                        ),
                                    name: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            "Sender name shown in the inbox instead of the sender's own. Supports Liquid templating. Leave out or empty to use the sender's name."
                                        ),
                                    integrationId: zod
                                        .number()
                                        .describe(
                                            "ID of the project's email sender integration that sends this email. Transactional sends need a verified sender."
                                        ),
                                })
                                .optional()
                                .describe(
                                    'The sender a transactional template sends from. A template made transactional without one gets the sender it was made transactional with.'
                                ),
                            replyTo: zod
                                .string()
                                .optional()
                                .describe(
                                    "Reply-to address for a transactional template. Separate several addresses with commas. Supports Liquid templating. Leave empty to use the sender's default reply-to."
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe('Email message content. Replaced as a whole on update — send the complete object.'),
                push: zod
                    .union([
                        zod.object({
                            title: zod
                                .string()
                                .max(messagingTemplatesCreateBodyDraftContentOnePushOneTitleMax)
                                .optional()
                                .describe(
                                    'Notification title. Supports Liquid templating, such as {{ variables.name }}. Required in `content` for push-type templates.'
                                ),
                            body: zod
                                .string()
                                .max(messagingTemplatesCreateBodyDraftContentOnePushOneBodyMax)
                                .optional()
                                .describe(
                                    'Notification body text. Supports Liquid templating. Required in `content` for push-type templates.'
                                ),
                            image: zod
                                .string()
                                .max(messagingTemplatesCreateBodyDraftContentOnePushOneImageMax)
                                .optional()
                                .describe('URL of an image to show in the notification. Supports Liquid templating.'),
                            link: zod
                                .string()
                                .max(messagingTemplatesCreateBodyDraftContentOnePushOneLinkMax)
                                .optional()
                                .describe(
                                    'Where a tap should take the person, such as myapp:\/\/orders\/123 or a web URL. Sent to the app as the \"link\" key in the custom data. Supports Liquid templating.'
                                ),
                            channels: zod
                                .array(zod.number())
                                .max(messagingTemplatesCreateBodyDraftContentOnePushOneChannelsMax)
                                .optional()
                                .describe(
                                    "IDs of the project's Firebase and APNs integrations to send through. Each person gets the notification on every device they registered with one of these apps."
                                ),
                            data: zod
                                .record(
                                    zod.string(),
                                    zod.string().max(messagingTemplatesCreateBodyDraftContentOnePushOneDataMaxOne)
                                )
                                .optional()
                                .describe(
                                    'Custom key-value data delivered to the app. Values are strings and support Liquid templating.'
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Push notification content, for push-type templates. Replaced as a whole on update — send the complete object.'
                    ),
            }),
            zod.null(),
        ])
        .optional()
        .describe(
            "Unpublished edits to a transactional template's content. Sends keep using `content`. Saving `content` publishes it and clears the draft. Set null to discard the draft."
        ),
})

export const messagingTemplatesUpdateBodyNameMax = 400

export const messagingTemplatesUpdateBodyTagsItemMax = 255

export const messagingTemplatesUpdateBodyTagsMax = 10

export const messagingTemplatesUpdateBodyContentOneTemplatingDefault = `liquid`
export const messagingTemplatesUpdateBodyContentOneEmailOneFromOneEmailMax = 254

export const messagingTemplatesUpdateBodyContentOnePushOneTitleMax = 1000

export const messagingTemplatesUpdateBodyContentOnePushOneBodyMax = 4000

export const messagingTemplatesUpdateBodyContentOnePushOneImageMax = 2000

export const messagingTemplatesUpdateBodyContentOnePushOneLinkMax = 2000

export const messagingTemplatesUpdateBodyContentOnePushOneChannelsMax = 20

export const messagingTemplatesUpdateBodyContentOnePushOneDataMaxOne = 4000

export const messagingTemplatesUpdateBodyTypeMax = 24

export const messagingTemplatesUpdateBodyDraftContentOneTemplatingDefault = `liquid`
export const messagingTemplatesUpdateBodyDraftContentOneEmailOneFromOneEmailMax = 254

export const messagingTemplatesUpdateBodyDraftContentOnePushOneTitleMax = 1000

export const messagingTemplatesUpdateBodyDraftContentOnePushOneBodyMax = 4000

export const messagingTemplatesUpdateBodyDraftContentOnePushOneImageMax = 2000

export const messagingTemplatesUpdateBodyDraftContentOnePushOneLinkMax = 2000

export const messagingTemplatesUpdateBodyDraftContentOnePushOneChannelsMax = 20

export const messagingTemplatesUpdateBodyDraftContentOnePushOneDataMaxOne = 4000

export const MessagingTemplatesUpdateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(messagingTemplatesUpdateBodyNameMax)
        .describe('Human-readable template name shown in the library.'),
    description: zod.string().optional().describe('What the template is for and when to use it.'),
    tags: zod
        .array(zod.string().max(messagingTemplatesUpdateBodyTagsItemMax))
        .max(messagingTemplatesUpdateBodyTagsMax)
        .optional()
        .describe(
            'Tags for organizing templates, for example by team or use case. Tags are shared with the rest of the project. Omit to keep the current tags, send an empty list to remove them all.'
        ),
    content: zod
        .object({
            templating: zod
                .enum(['liquid'])
                .describe('\* `liquid` - liquid')
                .default(messagingTemplatesUpdateBodyContentOneTemplatingDefault)
                .describe(
                    "Templating language for the email content. Always 'liquid' — Liquid tags pass through verbatim.\n\n\* `liquid` - liquid"
                ),
            email: zod
                .union([
                    zod.object({
                        subject: zod
                            .string()
                            .optional()
                            .describe(
                                'Email subject line. Supports Liquid templating. Required in `content` for email-type templates. A `draft_content` may leave it blank until it is published.'
                            ),
                        text: zod
                            .string()
                            .optional()
                            .describe(
                                "Plain-text fallback body for clients that can't render the email. Written from the design's emailDocument when html is left out, unless the document sets attrs.ownPlainText to true."
                            ),
                        preheader: zod
                            .string()
                            .optional()
                            .describe(
                                'Preview text that most inboxes show after the subject. Supports Liquid templating.'
                            ),
                        html: zod
                            .string()
                            .optional()
                            .describe(
                                "Rendered email body — derived from the design at save time. The visual editor's save path supplies it directly; omit it otherwise."
                            ),
                        design: zod
                            .object({
                                emailDocument: zod
                                    .object({
                                        doc: zod
                                            .object({
                                                type: zod.enum(['doc']).optional(),
                                                attrs: zod.record(zod.string(), zod.unknown()).optional(),
                                                content: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                                            })
                                            .describe(
                                                'A TipTap document: {\"type\": \"doc\", \"attrs\": {\"page\": {...}}, \"content\": [blocks]}. After an old-editor edit it can hold only {attrs: {ownPlainText: true}}, which is sent back as it is.'
                                            ),
                                        version: zod.number().optional().describe('Set by the server.'),
                                        html: zod
                                            .string()
                                            .optional()
                                            .describe('Set by the server: the html the document rendered.'),
                                    })
                                    .optional()
                                    .describe(
                                        "The email editor's document. To write an email, send only {doc} here and leave out html: the server renders html and text and fills in the rest of the design."
                                    ),
                                body: zod
                                    .record(zod.string(), zod.unknown())
                                    .optional()
                                    .describe(
                                        "The old editor's design, which the server writes next to the document. Leave it out."
                                    ),
                            })
                            .optional()
                            .describe(
                                "The email editor's state. To write an email, send {emailDocument: {doc}}, where doc is the editor's document (blocks and styles in the designing-email-templates skill), and leave out html: the server renders html and text from the document and fills in the rest of the design. A design the old editor saved, without emailDocument, is still accepted and rendered."
                            ),
                        from: zod
                            .object({
                                email: zod
                                    .string()
                                    .max(messagingTemplatesUpdateBodyContentOneEmailOneFromOneEmailMax)
                                    .optional()
                                    .describe(
                                        "Address to send from instead of the sender's own. Must be on the sender's verified domain. Supports Liquid templating. Leave out or empty to use the sender's address."
                                    ),
                                name: zod
                                    .string()
                                    .optional()
                                    .describe(
                                        "Sender name shown in the inbox instead of the sender's own. Supports Liquid templating. Leave out or empty to use the sender's name."
                                    ),
                                integrationId: zod
                                    .number()
                                    .describe(
                                        "ID of the project's email sender integration that sends this email. Transactional sends need a verified sender."
                                    ),
                            })
                            .optional()
                            .describe(
                                'The sender a transactional template sends from. A template made transactional without one gets the sender it was made transactional with.'
                            ),
                        replyTo: zod
                            .string()
                            .optional()
                            .describe(
                                "Reply-to address for a transactional template. Separate several addresses with commas. Supports Liquid templating. Leave empty to use the sender's default reply-to."
                            ),
                    }),
                    zod.null(),
                ])
                .optional()
                .describe('Email message content. Replaced as a whole on update — send the complete object.'),
            push: zod
                .union([
                    zod.object({
                        title: zod
                            .string()
                            .max(messagingTemplatesUpdateBodyContentOnePushOneTitleMax)
                            .optional()
                            .describe(
                                'Notification title. Supports Liquid templating, such as {{ variables.name }}. Required in `content` for push-type templates.'
                            ),
                        body: zod
                            .string()
                            .max(messagingTemplatesUpdateBodyContentOnePushOneBodyMax)
                            .optional()
                            .describe(
                                'Notification body text. Supports Liquid templating. Required in `content` for push-type templates.'
                            ),
                        image: zod
                            .string()
                            .max(messagingTemplatesUpdateBodyContentOnePushOneImageMax)
                            .optional()
                            .describe('URL of an image to show in the notification. Supports Liquid templating.'),
                        link: zod
                            .string()
                            .max(messagingTemplatesUpdateBodyContentOnePushOneLinkMax)
                            .optional()
                            .describe(
                                'Where a tap should take the person, such as myapp:\/\/orders\/123 or a web URL. Sent to the app as the \"link\" key in the custom data. Supports Liquid templating.'
                            ),
                        channels: zod
                            .array(zod.number())
                            .max(messagingTemplatesUpdateBodyContentOnePushOneChannelsMax)
                            .optional()
                            .describe(
                                "IDs of the project's Firebase and APNs integrations to send through. Each person gets the notification on every device they registered with one of these apps."
                            ),
                        data: zod
                            .record(
                                zod.string(),
                                zod.string().max(messagingTemplatesUpdateBodyContentOnePushOneDataMaxOne)
                            )
                            .optional()
                            .describe(
                                'Custom key-value data delivered to the app. Values are strings and support Liquid templating.'
                            ),
                    }),
                    zod.null(),
                ])
                .optional()
                .describe(
                    'Push notification content, for push-type templates. Replaced as a whole on update — send the complete object.'
                ),
        })
        .optional()
        .describe('Template content keyed by channel. Replaced as a whole on update, not merged.'),
    type: zod
        .string()
        .max(messagingTemplatesUpdateBodyTypeMax)
        .optional()
        .describe("Message channel of the template: 'email' (the default) or 'push'."),
    message_category: zod
        .uuid()
        .nullish()
        .describe('Message category ID to file the template under. Must belong to the same project.'),
    deleted: zod.boolean().optional().describe('Soft-delete flag. Set true to remove the template from the library.'),
    sensitive: zod
        .boolean()
        .optional()
        .describe(
            "For emails that carry login codes, reset links or other secrets. PostHog keeps no copy of each sent email's body or filled-in subject, turns click tracking off by default, and records only the site address when click tracking is on. With click tracking and the project's workflow link tagging on, a link to the sender's domain without a query can also get the workflow run tag, so its clicks can count as sessions. PostHog adds no run tag to a link with a query. Can change at any time."
        ),
    click_tracking_enabled: zod
        .boolean()
        .nullish()
        .describe(
            'Whether links in emails sent from this template are rewritten to count clicks. Null uses the default: off when `sensitive` is true, on when `sensitive` is false. Set true to opt a sensitive template into click tracking, or false to turn click tracking off. Changing `sensitive` resets this to null unless `click_tracking_enabled` is sent in the same request.'
        ),
    draft_content: zod
        .union([
            zod.object({
                templating: zod
                    .enum(['liquid'])
                    .describe('\* `liquid` - liquid')
                    .default(messagingTemplatesUpdateBodyDraftContentOneTemplatingDefault)
                    .describe(
                        "Templating language for the email content. Always 'liquid' — Liquid tags pass through verbatim.\n\n\* `liquid` - liquid"
                    ),
                email: zod
                    .union([
                        zod.object({
                            subject: zod
                                .string()
                                .optional()
                                .describe(
                                    'Email subject line. Supports Liquid templating. Required in `content` for email-type templates. A `draft_content` may leave it blank until it is published.'
                                ),
                            text: zod
                                .string()
                                .optional()
                                .describe(
                                    "Plain-text fallback body for clients that can't render the email. Written from the design's emailDocument when html is left out, unless the document sets attrs.ownPlainText to true."
                                ),
                            preheader: zod
                                .string()
                                .optional()
                                .describe(
                                    'Preview text that most inboxes show after the subject. Supports Liquid templating.'
                                ),
                            html: zod
                                .string()
                                .optional()
                                .describe(
                                    "Rendered email body — derived from the design at save time. The visual editor's save path supplies it directly; omit it otherwise."
                                ),
                            design: zod
                                .object({
                                    emailDocument: zod
                                        .object({
                                            doc: zod
                                                .object({
                                                    type: zod.enum(['doc']).optional(),
                                                    attrs: zod.record(zod.string(), zod.unknown()).optional(),
                                                    content: zod
                                                        .array(zod.record(zod.string(), zod.unknown()))
                                                        .optional(),
                                                })
                                                .describe(
                                                    'A TipTap document: {\"type\": \"doc\", \"attrs\": {\"page\": {...}}, \"content\": [blocks]}. After an old-editor edit it can hold only {attrs: {ownPlainText: true}}, which is sent back as it is.'
                                                ),
                                            version: zod.number().optional().describe('Set by the server.'),
                                            html: zod
                                                .string()
                                                .optional()
                                                .describe('Set by the server: the html the document rendered.'),
                                        })
                                        .optional()
                                        .describe(
                                            "The email editor's document. To write an email, send only {doc} here and leave out html: the server renders html and text and fills in the rest of the design."
                                        ),
                                    body: zod
                                        .record(zod.string(), zod.unknown())
                                        .optional()
                                        .describe(
                                            "The old editor's design, which the server writes next to the document. Leave it out."
                                        ),
                                })
                                .optional()
                                .describe(
                                    "The email editor's state. To write an email, send {emailDocument: {doc}}, where doc is the editor's document (blocks and styles in the designing-email-templates skill), and leave out html: the server renders html and text from the document and fills in the rest of the design. A design the old editor saved, without emailDocument, is still accepted and rendered."
                                ),
                            from: zod
                                .object({
                                    email: zod
                                        .string()
                                        .max(messagingTemplatesUpdateBodyDraftContentOneEmailOneFromOneEmailMax)
                                        .optional()
                                        .describe(
                                            "Address to send from instead of the sender's own. Must be on the sender's verified domain. Supports Liquid templating. Leave out or empty to use the sender's address."
                                        ),
                                    name: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            "Sender name shown in the inbox instead of the sender's own. Supports Liquid templating. Leave out or empty to use the sender's name."
                                        ),
                                    integrationId: zod
                                        .number()
                                        .describe(
                                            "ID of the project's email sender integration that sends this email. Transactional sends need a verified sender."
                                        ),
                                })
                                .optional()
                                .describe(
                                    'The sender a transactional template sends from. A template made transactional without one gets the sender it was made transactional with.'
                                ),
                            replyTo: zod
                                .string()
                                .optional()
                                .describe(
                                    "Reply-to address for a transactional template. Separate several addresses with commas. Supports Liquid templating. Leave empty to use the sender's default reply-to."
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe('Email message content. Replaced as a whole on update — send the complete object.'),
                push: zod
                    .union([
                        zod.object({
                            title: zod
                                .string()
                                .max(messagingTemplatesUpdateBodyDraftContentOnePushOneTitleMax)
                                .optional()
                                .describe(
                                    'Notification title. Supports Liquid templating, such as {{ variables.name }}. Required in `content` for push-type templates.'
                                ),
                            body: zod
                                .string()
                                .max(messagingTemplatesUpdateBodyDraftContentOnePushOneBodyMax)
                                .optional()
                                .describe(
                                    'Notification body text. Supports Liquid templating. Required in `content` for push-type templates.'
                                ),
                            image: zod
                                .string()
                                .max(messagingTemplatesUpdateBodyDraftContentOnePushOneImageMax)
                                .optional()
                                .describe('URL of an image to show in the notification. Supports Liquid templating.'),
                            link: zod
                                .string()
                                .max(messagingTemplatesUpdateBodyDraftContentOnePushOneLinkMax)
                                .optional()
                                .describe(
                                    'Where a tap should take the person, such as myapp:\/\/orders\/123 or a web URL. Sent to the app as the \"link\" key in the custom data. Supports Liquid templating.'
                                ),
                            channels: zod
                                .array(zod.number())
                                .max(messagingTemplatesUpdateBodyDraftContentOnePushOneChannelsMax)
                                .optional()
                                .describe(
                                    "IDs of the project's Firebase and APNs integrations to send through. Each person gets the notification on every device they registered with one of these apps."
                                ),
                            data: zod
                                .record(
                                    zod.string(),
                                    zod.string().max(messagingTemplatesUpdateBodyDraftContentOnePushOneDataMaxOne)
                                )
                                .optional()
                                .describe(
                                    'Custom key-value data delivered to the app. Values are strings and support Liquid templating.'
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Push notification content, for push-type templates. Replaced as a whole on update — send the complete object.'
                    ),
            }),
            zod.null(),
        ])
        .optional()
        .describe(
            "Unpublished edits to a transactional template's content. Sends keep using `content`. Saving `content` publishes it and clears the draft. Set null to discard the draft."
        ),
})

export const messagingTemplatesPartialUpdateBodyNameMax = 400

export const messagingTemplatesPartialUpdateBodyTagsItemMax = 255

export const messagingTemplatesPartialUpdateBodyTagsMax = 10

export const messagingTemplatesPartialUpdateBodyContentOneTemplatingDefault = `liquid`
export const messagingTemplatesPartialUpdateBodyContentOneEmailOneFromOneEmailMax = 254

export const messagingTemplatesPartialUpdateBodyContentOnePushOneTitleMax = 1000

export const messagingTemplatesPartialUpdateBodyContentOnePushOneBodyMax = 4000

export const messagingTemplatesPartialUpdateBodyContentOnePushOneImageMax = 2000

export const messagingTemplatesPartialUpdateBodyContentOnePushOneLinkMax = 2000

export const messagingTemplatesPartialUpdateBodyContentOnePushOneChannelsMax = 20

export const messagingTemplatesPartialUpdateBodyContentOnePushOneDataMaxOne = 4000

export const messagingTemplatesPartialUpdateBodyTypeMax = 24

export const messagingTemplatesPartialUpdateBodyDraftContentOneTemplatingDefault = `liquid`
export const messagingTemplatesPartialUpdateBodyDraftContentOneEmailOneFromOneEmailMax = 254

export const messagingTemplatesPartialUpdateBodyDraftContentOnePushOneTitleMax = 1000

export const messagingTemplatesPartialUpdateBodyDraftContentOnePushOneBodyMax = 4000

export const messagingTemplatesPartialUpdateBodyDraftContentOnePushOneImageMax = 2000

export const messagingTemplatesPartialUpdateBodyDraftContentOnePushOneLinkMax = 2000

export const messagingTemplatesPartialUpdateBodyDraftContentOnePushOneChannelsMax = 20

export const messagingTemplatesPartialUpdateBodyDraftContentOnePushOneDataMaxOne = 4000

export const MessagingTemplatesPartialUpdateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(messagingTemplatesPartialUpdateBodyNameMax)
        .optional()
        .describe('Human-readable template name shown in the library.'),
    description: zod.string().optional().describe('What the template is for and when to use it.'),
    tags: zod
        .array(zod.string().max(messagingTemplatesPartialUpdateBodyTagsItemMax))
        .max(messagingTemplatesPartialUpdateBodyTagsMax)
        .optional()
        .describe(
            'Tags for organizing templates, for example by team or use case. Tags are shared with the rest of the project. Omit to keep the current tags, send an empty list to remove them all.'
        ),
    content: zod
        .object({
            templating: zod
                .enum(['liquid'])
                .describe('\* `liquid` - liquid')
                .default(messagingTemplatesPartialUpdateBodyContentOneTemplatingDefault)
                .describe(
                    "Templating language for the email content. Always 'liquid' — Liquid tags pass through verbatim.\n\n\* `liquid` - liquid"
                ),
            email: zod
                .union([
                    zod.object({
                        subject: zod
                            .string()
                            .optional()
                            .describe(
                                'Email subject line. Supports Liquid templating. Required in `content` for email-type templates. A `draft_content` may leave it blank until it is published.'
                            ),
                        text: zod
                            .string()
                            .optional()
                            .describe(
                                "Plain-text fallback body for clients that can't render the email. Written from the design's emailDocument when html is left out, unless the document sets attrs.ownPlainText to true."
                            ),
                        preheader: zod
                            .string()
                            .optional()
                            .describe(
                                'Preview text that most inboxes show after the subject. Supports Liquid templating.'
                            ),
                        html: zod
                            .string()
                            .optional()
                            .describe(
                                "Rendered email body — derived from the design at save time. The visual editor's save path supplies it directly; omit it otherwise."
                            ),
                        design: zod
                            .object({
                                emailDocument: zod
                                    .object({
                                        doc: zod
                                            .object({
                                                type: zod.enum(['doc']).optional(),
                                                attrs: zod.record(zod.string(), zod.unknown()).optional(),
                                                content: zod.array(zod.record(zod.string(), zod.unknown())).optional(),
                                            })
                                            .describe(
                                                'A TipTap document: {\"type\": \"doc\", \"attrs\": {\"page\": {...}}, \"content\": [blocks]}. After an old-editor edit it can hold only {attrs: {ownPlainText: true}}, which is sent back as it is.'
                                            ),
                                        version: zod.number().optional().describe('Set by the server.'),
                                        html: zod
                                            .string()
                                            .optional()
                                            .describe('Set by the server: the html the document rendered.'),
                                    })
                                    .optional()
                                    .describe(
                                        "The email editor's document. To write an email, send only {doc} here and leave out html: the server renders html and text and fills in the rest of the design."
                                    ),
                                body: zod
                                    .record(zod.string(), zod.unknown())
                                    .optional()
                                    .describe(
                                        "The old editor's design, which the server writes next to the document. Leave it out."
                                    ),
                            })
                            .optional()
                            .describe(
                                "The email editor's state. To write an email, send {emailDocument: {doc}}, where doc is the editor's document (blocks and styles in the designing-email-templates skill), and leave out html: the server renders html and text from the document and fills in the rest of the design. A design the old editor saved, without emailDocument, is still accepted and rendered."
                            ),
                        from: zod
                            .object({
                                email: zod
                                    .string()
                                    .max(messagingTemplatesPartialUpdateBodyContentOneEmailOneFromOneEmailMax)
                                    .optional()
                                    .describe(
                                        "Address to send from instead of the sender's own. Must be on the sender's verified domain. Supports Liquid templating. Leave out or empty to use the sender's address."
                                    ),
                                name: zod
                                    .string()
                                    .optional()
                                    .describe(
                                        "Sender name shown in the inbox instead of the sender's own. Supports Liquid templating. Leave out or empty to use the sender's name."
                                    ),
                                integrationId: zod
                                    .number()
                                    .describe(
                                        "ID of the project's email sender integration that sends this email. Transactional sends need a verified sender."
                                    ),
                            })
                            .optional()
                            .describe(
                                'The sender a transactional template sends from. A template made transactional without one gets the sender it was made transactional with.'
                            ),
                        replyTo: zod
                            .string()
                            .optional()
                            .describe(
                                "Reply-to address for a transactional template. Separate several addresses with commas. Supports Liquid templating. Leave empty to use the sender's default reply-to."
                            ),
                    }),
                    zod.null(),
                ])
                .optional()
                .describe('Email message content. Replaced as a whole on update — send the complete object.'),
            push: zod
                .union([
                    zod.object({
                        title: zod
                            .string()
                            .max(messagingTemplatesPartialUpdateBodyContentOnePushOneTitleMax)
                            .optional()
                            .describe(
                                'Notification title. Supports Liquid templating, such as {{ variables.name }}. Required in `content` for push-type templates.'
                            ),
                        body: zod
                            .string()
                            .max(messagingTemplatesPartialUpdateBodyContentOnePushOneBodyMax)
                            .optional()
                            .describe(
                                'Notification body text. Supports Liquid templating. Required in `content` for push-type templates.'
                            ),
                        image: zod
                            .string()
                            .max(messagingTemplatesPartialUpdateBodyContentOnePushOneImageMax)
                            .optional()
                            .describe('URL of an image to show in the notification. Supports Liquid templating.'),
                        link: zod
                            .string()
                            .max(messagingTemplatesPartialUpdateBodyContentOnePushOneLinkMax)
                            .optional()
                            .describe(
                                'Where a tap should take the person, such as myapp:\/\/orders\/123 or a web URL. Sent to the app as the \"link\" key in the custom data. Supports Liquid templating.'
                            ),
                        channels: zod
                            .array(zod.number())
                            .max(messagingTemplatesPartialUpdateBodyContentOnePushOneChannelsMax)
                            .optional()
                            .describe(
                                "IDs of the project's Firebase and APNs integrations to send through. Each person gets the notification on every device they registered with one of these apps."
                            ),
                        data: zod
                            .record(
                                zod.string(),
                                zod.string().max(messagingTemplatesPartialUpdateBodyContentOnePushOneDataMaxOne)
                            )
                            .optional()
                            .describe(
                                'Custom key-value data delivered to the app. Values are strings and support Liquid templating.'
                            ),
                    }),
                    zod.null(),
                ])
                .optional()
                .describe(
                    'Push notification content, for push-type templates. Replaced as a whole on update — send the complete object.'
                ),
        })
        .optional()
        .describe('Template content keyed by channel. Replaced as a whole on update, not merged.'),
    type: zod
        .string()
        .max(messagingTemplatesPartialUpdateBodyTypeMax)
        .optional()
        .describe("Message channel of the template: 'email' (the default) or 'push'."),
    message_category: zod
        .uuid()
        .nullish()
        .describe('Message category ID to file the template under. Must belong to the same project.'),
    deleted: zod.boolean().optional().describe('Soft-delete flag. Set true to remove the template from the library.'),
    sensitive: zod
        .boolean()
        .optional()
        .describe(
            "For emails that carry login codes, reset links or other secrets. PostHog keeps no copy of each sent email's body or filled-in subject, turns click tracking off by default, and records only the site address when click tracking is on. With click tracking and the project's workflow link tagging on, a link to the sender's domain without a query can also get the workflow run tag, so its clicks can count as sessions. PostHog adds no run tag to a link with a query. Can change at any time."
        ),
    click_tracking_enabled: zod
        .boolean()
        .nullish()
        .describe(
            'Whether links in emails sent from this template are rewritten to count clicks. Null uses the default: off when `sensitive` is true, on when `sensitive` is false. Set true to opt a sensitive template into click tracking, or false to turn click tracking off. Changing `sensitive` resets this to null unless `click_tracking_enabled` is sent in the same request.'
        ),
    draft_content: zod
        .union([
            zod.object({
                templating: zod
                    .enum(['liquid'])
                    .describe('\* `liquid` - liquid')
                    .default(messagingTemplatesPartialUpdateBodyDraftContentOneTemplatingDefault)
                    .describe(
                        "Templating language for the email content. Always 'liquid' — Liquid tags pass through verbatim.\n\n\* `liquid` - liquid"
                    ),
                email: zod
                    .union([
                        zod.object({
                            subject: zod
                                .string()
                                .optional()
                                .describe(
                                    'Email subject line. Supports Liquid templating. Required in `content` for email-type templates. A `draft_content` may leave it blank until it is published.'
                                ),
                            text: zod
                                .string()
                                .optional()
                                .describe(
                                    "Plain-text fallback body for clients that can't render the email. Written from the design's emailDocument when html is left out, unless the document sets attrs.ownPlainText to true."
                                ),
                            preheader: zod
                                .string()
                                .optional()
                                .describe(
                                    'Preview text that most inboxes show after the subject. Supports Liquid templating.'
                                ),
                            html: zod
                                .string()
                                .optional()
                                .describe(
                                    "Rendered email body — derived from the design at save time. The visual editor's save path supplies it directly; omit it otherwise."
                                ),
                            design: zod
                                .object({
                                    emailDocument: zod
                                        .object({
                                            doc: zod
                                                .object({
                                                    type: zod.enum(['doc']).optional(),
                                                    attrs: zod.record(zod.string(), zod.unknown()).optional(),
                                                    content: zod
                                                        .array(zod.record(zod.string(), zod.unknown()))
                                                        .optional(),
                                                })
                                                .describe(
                                                    'A TipTap document: {\"type\": \"doc\", \"attrs\": {\"page\": {...}}, \"content\": [blocks]}. After an old-editor edit it can hold only {attrs: {ownPlainText: true}}, which is sent back as it is.'
                                                ),
                                            version: zod.number().optional().describe('Set by the server.'),
                                            html: zod
                                                .string()
                                                .optional()
                                                .describe('Set by the server: the html the document rendered.'),
                                        })
                                        .optional()
                                        .describe(
                                            "The email editor's document. To write an email, send only {doc} here and leave out html: the server renders html and text and fills in the rest of the design."
                                        ),
                                    body: zod
                                        .record(zod.string(), zod.unknown())
                                        .optional()
                                        .describe(
                                            "The old editor's design, which the server writes next to the document. Leave it out."
                                        ),
                                })
                                .optional()
                                .describe(
                                    "The email editor's state. To write an email, send {emailDocument: {doc}}, where doc is the editor's document (blocks and styles in the designing-email-templates skill), and leave out html: the server renders html and text from the document and fills in the rest of the design. A design the old editor saved, without emailDocument, is still accepted and rendered."
                                ),
                            from: zod
                                .object({
                                    email: zod
                                        .string()
                                        .max(messagingTemplatesPartialUpdateBodyDraftContentOneEmailOneFromOneEmailMax)
                                        .optional()
                                        .describe(
                                            "Address to send from instead of the sender's own. Must be on the sender's verified domain. Supports Liquid templating. Leave out or empty to use the sender's address."
                                        ),
                                    name: zod
                                        .string()
                                        .optional()
                                        .describe(
                                            "Sender name shown in the inbox instead of the sender's own. Supports Liquid templating. Leave out or empty to use the sender's name."
                                        ),
                                    integrationId: zod
                                        .number()
                                        .describe(
                                            "ID of the project's email sender integration that sends this email. Transactional sends need a verified sender."
                                        ),
                                })
                                .optional()
                                .describe(
                                    'The sender a transactional template sends from. A template made transactional without one gets the sender it was made transactional with.'
                                ),
                            replyTo: zod
                                .string()
                                .optional()
                                .describe(
                                    "Reply-to address for a transactional template. Separate several addresses with commas. Supports Liquid templating. Leave empty to use the sender's default reply-to."
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe('Email message content. Replaced as a whole on update — send the complete object.'),
                push: zod
                    .union([
                        zod.object({
                            title: zod
                                .string()
                                .max(messagingTemplatesPartialUpdateBodyDraftContentOnePushOneTitleMax)
                                .optional()
                                .describe(
                                    'Notification title. Supports Liquid templating, such as {{ variables.name }}. Required in `content` for push-type templates.'
                                ),
                            body: zod
                                .string()
                                .max(messagingTemplatesPartialUpdateBodyDraftContentOnePushOneBodyMax)
                                .optional()
                                .describe(
                                    'Notification body text. Supports Liquid templating. Required in `content` for push-type templates.'
                                ),
                            image: zod
                                .string()
                                .max(messagingTemplatesPartialUpdateBodyDraftContentOnePushOneImageMax)
                                .optional()
                                .describe('URL of an image to show in the notification. Supports Liquid templating.'),
                            link: zod
                                .string()
                                .max(messagingTemplatesPartialUpdateBodyDraftContentOnePushOneLinkMax)
                                .optional()
                                .describe(
                                    'Where a tap should take the person, such as myapp:\/\/orders\/123 or a web URL. Sent to the app as the \"link\" key in the custom data. Supports Liquid templating.'
                                ),
                            channels: zod
                                .array(zod.number())
                                .max(messagingTemplatesPartialUpdateBodyDraftContentOnePushOneChannelsMax)
                                .optional()
                                .describe(
                                    "IDs of the project's Firebase and APNs integrations to send through. Each person gets the notification on every device they registered with one of these apps."
                                ),
                            data: zod
                                .record(
                                    zod.string(),
                                    zod
                                        .string()
                                        .max(messagingTemplatesPartialUpdateBodyDraftContentOnePushOneDataMaxOne)
                                )
                                .optional()
                                .describe(
                                    'Custom key-value data delivered to the app. Values are strings and support Liquid templating.'
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Push notification content, for push-type templates. Replaced as a whole on update — send the complete object.'
                    ),
            }),
            zod.null(),
        ])
        .optional()
        .describe(
            "Unpublished edits to a transactional template's content. Sends keep using `content`. Saving `content` publishes it and clears the draft. Set null to discard the draft."
        ),
})

export const messagingTemplatesDesignPartialUpdateBodyOperationsItemPathItemMin = 0

export const messagingTemplatesDesignPartialUpdateBodyOperationsItemPathMax = 32

export const messagingTemplatesDesignPartialUpdateBodyOperationsMax = 100

export const MessagingTemplatesDesignPartialUpdateBody = /* @__PURE__ */ zod.object({
    operations: zod
        .array(
            zod.object({
                op: zod
                    .enum([
                        'update_content',
                        'update_column',
                        'update_row',
                        'update_body',
                        'add_content',
                        'remove_content',
                        'move_content',
                        'add_row',
                        'remove_row',
                        'replace_node',
                        'insert_node',
                        'remove_node',
                        'update_node_attrs',
                        'update_page',
                    ])
                    .describe(
                        '\* `update_content` - update_content\n\* `update_column` - update_column\n\* `update_row` - update_row\n\* `update_body` - update_body\n\* `add_content` - add_content\n\* `remove_content` - remove_content\n\* `move_content` - move_content\n\* `add_row` - add_row\n\* `remove_row` - remove_row\n\* `replace_node` - replace_node\n\* `insert_node` - insert_node\n\* `remove_node` - remove_node\n\* `update_node_attrs` - update_node_attrs\n\* `update_page` - update_page'
                    )
                    .describe(
                        "Design edit. For an email whose design has an emailDocument (the email editor's document), use the document operations, which address a node by path, its child indexes from the document root, so [0] is the first block and [1, 0] the first child of the second block: replace_node {path, node}, insert_node {path, node} (inserts before that index; one past the last child appends), remove_node {path}, update_node_attrs {path, patch} (deep-merges into the node's attrs, a null leaf deletes the key) and update_page {patch} (deep-merges into the page style in doc.attrs.page). The rest edit an older Unlayer design by block id. update_content {id, patch}: deep-merge patch into the content block's fields (a null leaf deletes that key) — the surgical path, e.g. change just values.text. update_row \/ update_column {id, patch} and update_body {patch}: same deep-merge for row\/column\/body-level settings. add_content {column_id, content, index?}: insert a content block into a column (id and Unlayer numbering are filled in for you). remove_content {id} \/ move_content {id, column_id, index?}: delete or relocate a block. add_row {row, index?} \/ remove_row {id}: add or delete a row.\n\n\* `update_content` - update_content\n\* `update_column` - update_column\n\* `update_row` - update_row\n\* `update_body` - update_body\n\* `add_content` - add_content\n\* `remove_content` - remove_content\n\* `move_content` - move_content\n\* `add_row` - add_row\n\* `remove_row` - remove_row\n\* `replace_node` - replace_node\n\* `insert_node` - insert_node\n\* `remove_node` - remove_node\n\* `update_node_attrs` - update_node_attrs\n\* `update_page` - update_page"
                    ),
                id: zod
                    .string()
                    .optional()
                    .describe(
                        'Target node id. Required for update_content\/column\/row, remove_content, remove_row, move_content.'
                    ),
                column_id: zod
                    .string()
                    .optional()
                    .describe('Target column id. Required for add_content and move_content.'),
                patch: zod
                    .unknown()
                    .optional()
                    .describe(
                        "update_\* only. For update_node_attrs, the node attrs to change, and for update_page, the page style to change, e.g. {bodyBackgroundColor: '#f5f5f5'}. Otherwise partial fields deep-merged into the existing node; a null leaf deletes that key. e.g. {values: {text: '<p>Hi<\/p>'}} changes only the block's text."
                    ),
                content: zod
                    .unknown()
                    .optional()
                    .describe(
                        "add_content only. A content block {type, values: {...}}; omit id and values._meta — they're assigned server-side. type is one of text, heading, button, image, divider, html, etc."
                    ),
                row: zod
                    .unknown()
                    .optional()
                    .describe(
                        'add_row only. A full row {cells, columns: [{contents: [...], values}], values}; ids and Unlayer numbering are assigned server-side for the row and everything nested in it.'
                    ),
                path: zod
                    .array(zod.number().min(messagingTemplatesDesignPartialUpdateBodyOperationsItemPathItemMin))
                    .max(messagingTemplatesDesignPartialUpdateBodyOperationsItemPathMax)
                    .optional()
                    .describe(
                        'Document operations only. Child indexes from the document root to the node, e.g. [2] or [1, 0].'
                    ),
                node: zod
                    .unknown()
                    .optional()
                    .describe(
                        "replace_node and insert_node only. A document node, e.g. {type: 'paragraph', content: [...]}."
                    ),
                index: zod
                    .number()
                    .optional()
                    .describe('add_\*\/move_content only. 0-based insert position; omit to append to the end.'),
            })
        )
        .max(messagingTemplatesDesignPartialUpdateBodyOperationsMax)
        .optional()
        .describe(
            "Ordered edits applied atomically to a template's Unlayer design: the stored design is read, the ops are applied in order, the result is validated and re-rendered to HTML, and it's saved only if valid — otherwise the template is unchanged. Reference blocks by id so you never resend the whole design."
        ),
})

/**
 * Make this template sendable over the transactional email API, or the transactional push API for a push template. This creates the workflow that sends it, with its own metrics, run history and versions. This can't be undone: the template stays transactional. Transactional sends ignore marketing opt-outs. Calling it again on a transactional template changes nothing. Needs the `transactional_email:write` scope, the same scope as sending. A key with `hog_flow:write` also works, but that scope reaches the rest of Workflows too. Without `hog_flow:read`, the response leaves out `content` and `draft_content`.
 * @summary Make a template transactional
 */
export const MessagingTemplatesMakeTransactionalCreateBody = /* @__PURE__ */ zod.object({
    from_integration_id: zod
        .number()
        .nullish()
        .describe(
            "ID of the verified email sender integration the email is sent from. Defaults to the project's default sender. Ignored for push templates."
        ),
    expected_type: zod
        .enum(['email', 'push'])
        .describe('\* `email` - email\n\* `push` - push')
        .optional()
        .describe(
            "The template type the caller means to make transactional. A template of another type is refused, so a push tool can't make an email template transactional, and the other way round.\n\n\* `email` - email\n\* `push` - push"
        ),
})

/**
 * Send one transactional email from this template to one recipient. The template must be made transactional first. `message_data` fills the template's `{{ variables.* }}` placeholders. Transactional emails skip opt-outs and frequency caps. Send an `Idempotency-Key` header to retry safely without sending the email twice. Needs the `transactional_email:write` scope. A key with `hog_flow:write` also works, but that scope reaches the rest of Workflows too.
 * @summary Send a transactional email
 */
export const messagingTemplatesSendCreateBodyIdentifiersOneDistinctIdMax = 400

export const MessagingTemplatesSendCreateBody = /* @__PURE__ */ zod.object({
    to: zod.email().describe('Email address of the recipient.'),
    message_data: zod
        .record(zod.string(), zod.unknown())
        .optional()
        .describe(
            'Data for the template\'s Liquid placeholders, available as `variables`. For example `{\"reset_link\": \"https:\/\/...\"}` fills `{{ variables.reset_link }}`.'
        ),
    identifiers: zod
        .object({
            distinct_id: zod
                .string()
                .max(messagingTemplatesSendCreateBodyIdentifiersOneDistinctIdMax)
                .nullish()
                .describe(
                    "Distinct ID the email's engagement events (sent, delivered, opened, clicked, bounced) are captured under. Defaults to the recipient's email address. The events join the person who has this ID, or start a new person when nobody has it. No events are captured when the project's engagement events setting is off, or when `tracking` or `capture_engagement` turns engagement off for a send with `template_key`. The template can't read the person's properties, so pass everything it needs in `message_data`."
                ),
        })
        .optional()
        .describe('Who the email is for, used to attribute engagement events.'),
})

/**
 * Change the description, the tags or the linked source file. The content always comes from your code, so it can't change here.
 * @summary Update an email sent from code
 */
export const transactionalCodeEmailsPartialUpdateBodyDescriptionMax = 1000

export const transactionalCodeEmailsPartialUpdateBodyTagsItemMax = 255

export const transactionalCodeEmailsPartialUpdateBodyTagsMax = 10

export const transactionalCodeEmailsPartialUpdateBodySourceUrlOneMax = 2048

export const transactionalCodeEmailsPartialUpdateBodySourceUrlTwoMax = 0

export const TransactionalCodeEmailsPartialUpdateBody = /* @__PURE__ */ zod.object({
    description: zod
        .string()
        .max(transactionalCodeEmailsPartialUpdateBodyDescriptionMax)
        .optional()
        .describe('What the email is for.'),
    tags: zod
        .array(zod.string().max(transactionalCodeEmailsPartialUpdateBodyTagsItemMax))
        .max(transactionalCodeEmailsPartialUpdateBodyTagsMax)
        .optional()
        .describe(
            'Tags for organizing transactional emails. Replaces the current tags. Send an empty list to remove them all.'
        ),
    source_url: zod
        .union([
            zod.url().max(transactionalCodeEmailsPartialUpdateBodySourceUrlOneMax).nullable(),
            zod.string().max(transactionalCodeEmailsPartialUpdateBodySourceUrlTwoMax),
        ])
        .optional()
        .describe(
            'A link to the file in your repository that sends this email, such as a GitHub or GitLab file link. Must start with http:\/\/ or https:\/\/. Send null or an empty string to unlink it.'
        ),
})
