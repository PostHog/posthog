/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 7 enabled ops
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

/**
 * Send one transactional email to one recipient. Name a template made transactional in `template_id`, and `message_data` fills its `{{ variables.* }}` placeholders. Or send content your code rendered with a `template_key`, a `subject` and `html` or `text`: PostHog sends it as is, and its metrics and run history group under the key. Transactional emails skip opt-outs and frequency caps. Send an `Idempotency-Key` header to retry safely without sending the email twice. Needs the `transactional_email:write` scope. A key with `hog_flow:write` also works, but that scope reaches the rest of Workflows too.
 * @summary Send a transactional email
 */
export const MessagingSendEmailCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const MessagingSendEmailCreateHeader = () => zod.object({
    'Idempotency-Key': zod
        .string()
        .optional()
        .describe(
            "A unique key for this email, 1 to 255 visible ASCII characters. Retrying with the same key and the same request within 7 days sends nothing new and returns the first send's `message_id`. Reusing a key for a different request returns a 422."
        ),
})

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

export const MessagingSendEmailCreateBody = () => zod.strictObject({
    to: zod.email().describe('Email address of the recipient.'),
    message_data: zod
        .record(zod.string(), zod.unknown())
        .optional()
        .describe(
            'Data for the template\'s Liquid placeholders, available as `variables`. For example `{\"reset_link\": \"https:\/\/...\"}` fills `{{ variables.reset_link }}`.'
        ),
    template_id: zod
        .string()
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
            zod.strictObject({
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
            zod.strictObject({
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

export const MessagingTemplatesListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const messagingTemplatesListQueryBasicDefault = false
export const messagingTemplatesListQuerySearchDefault = ``
export const messagingTemplatesListQuerySearchMax = 400

export const messagingTemplatesListQueryTagsItemMax = 255

export const messagingTemplatesListQueryTagsMax = 500

export const MessagingTemplatesListQueryParams = () => zod.object({
    basic: zod
        .boolean()
        .default(messagingTemplatesListQueryBasicDefault)
        .describe(
            'With true, leave out `content` and `draft_content` from each template, for lists that show names and metadata only. `has_draft` still says whether a draft exists.'
        ),
    created_by: zod.number().optional().describe('List only templates created by the user with this ID.'),
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    search: zod
        .string()
        .max(messagingTemplatesListQuerySearchMax)
        .default(messagingTemplatesListQuerySearchDefault)
        .describe('List only templates whose name, description or a tag contains this text, ignoring case.'),
    tags: zod
        .array(zod.string().max(messagingTemplatesListQueryTagsItemMax))
        .max(messagingTemplatesListQueryTagsMax)
        .optional()
        .describe('List only templates that carry at least one of these tags. Repeat the parameter for each tag.'),
    transactional: zod
        .boolean()
        .nullish()
        .describe(
            'With true, list only templates sent over the transactional email API. With false, only the others. Leave out to list all templates.'
        ),
})

export const MessagingTemplatesCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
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

export const MessagingTemplatesCreateBody = () => zod.strictObject({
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
        .strictObject({
            templating: zod
                .enum(['liquid'])
                .describe('\* `liquid` - liquid')
                .default(messagingTemplatesCreateBodyContentOneTemplatingDefault)
                .describe(
                    "Templating language for the email content. Always 'liquid' — Liquid tags pass through verbatim.\n\n\* `liquid` - liquid"
                ),
            email: zod
                .union([
                    zod.strictObject({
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
                        design: zod
                            .looseObject({
                                emailDocument: zod
                                    .looseObject({
                                        doc: zod
                                            .looseObject({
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
                            .strictObject({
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
                    zod.strictObject({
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
        .string()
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
})

export const MessagingTemplatesRetrieveParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this message template.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const MessagingTemplatesPartialUpdateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this message template.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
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

export const MessagingTemplatesPartialUpdateBody = () => zod.strictObject({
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
        .strictObject({
            templating: zod
                .enum(['liquid'])
                .describe('\* `liquid` - liquid')
                .default(messagingTemplatesPartialUpdateBodyContentOneTemplatingDefault)
                .describe(
                    "Templating language for the email content. Always 'liquid' — Liquid tags pass through verbatim.\n\n\* `liquid` - liquid"
                ),
            email: zod
                .union([
                    zod.strictObject({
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
                        design: zod
                            .looseObject({
                                emailDocument: zod
                                    .looseObject({
                                        doc: zod
                                            .looseObject({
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
                            .strictObject({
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
                    zod.strictObject({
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
        .string()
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
})

export const MessagingTemplatesDesignPartialUpdateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this message template.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const messagingTemplatesDesignPartialUpdateBodyOperationsItemPathItemMin = 0

export const messagingTemplatesDesignPartialUpdateBodyOperationsItemPathMax = 32

export const messagingTemplatesDesignPartialUpdateBodyOperationsMax = 100

export const MessagingTemplatesDesignPartialUpdateBody = () => zod.strictObject({
    operations: zod
        .array(
            zod.strictObject({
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
export const MessagingTemplatesMakeTransactionalCreateParams = () => zod.object({
    id: zod.string().describe('A UUID string identifying this message template.'),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const MessagingTemplatesMakeTransactionalCreateBody = () => zod.strictObject({
    from_integration_id: zod
        .number()
        .nullish()
        .describe(
            "ID of the verified email sender integration the email is sent from. Defaults to the project's default sender. Ignored for push templates."
        ),
})
