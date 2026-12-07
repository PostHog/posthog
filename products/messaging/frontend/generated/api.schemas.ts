/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
/**
 * Data for the template's Liquid placeholders, available as `variables`. For example `{"reset_link": "https://..."}` fills `{{ variables.reset_link }}`.
 */
export type SendEmailApiMessageData = { [key: string]: unknown }

/**
 * What PostHog tracks for the email your code rendered. `true` tracks opens and clicks and captures engagement events. `false` turns off all of it, now and for any kind of tracking added later. An object sets each kind on its own, and a kind it leaves out keeps its default. Without `clicks`, PostHog follows the matched template's `click_tracking_enabled` setting (unless the send marks `sensitive: true` on a non-sensitive template), and otherwise tracks clicks only when the email is not sensitive. Pass `tracking: true` or `tracking: { clicks: true }` to opt a sensitive email into click tracking, or `tracking: { clicks: false }` to keep links direct even if its matched template opted in. Click tracking on a sensitive email, with the project's workflow link tagging on, can also put the workflow run tag on its links to the sender's domain without a query. A link with `data-ph-no-track` keeps its own address, so an app link still opens the app. Click tracking needs open tracking. A project whose admin turned engagement capture off captures nothing, whatever the send says. The object form needs a JSON body.
 */
export type SendEmailApiTracking =
    | boolean
    | {
          /** Whether PostHog adds its open pixel to the email. Defaults to true. */
          opens?: boolean
          /** Whether the email's links go through a redirect that counts clicks. When omitted, follows the matched template's `click_tracking_enabled` setting (unless the send marks `sensitive: true` on a non-sensitive template), and otherwise defaults to false on sensitive emails and true on others. Pass `false` to keep links direct even if the matched template opted in. Needs `opens`. A link with `data-ph-no-track` keeps its own address. */
          clicks?: boolean
          /** Whether the email's engagement events (sent, delivered, opened, clicked, bounced) are captured as analytics events of the recipient. Defaults to true. */
          engagement?: boolean
      }

/**
 * Extra headers for the email your code rendered, as an object of name and value: up to 8 of `In-Reply-To`, `References`, `List-Unsubscribe`, `List-Unsubscribe-Post`, `List-Id` and your own `X-` headers. `X-PostHog-` and `X-SES-` are reserved. A header PostHog sets itself keeps PostHog's value.
 * @nullable
 */
export type SendEmailApiHeaders = { [key: string]: string } | null

/**
 * Tags for the email your code rendered, as an object of name and value, such as `{"plan": "pro"}`: up to 10, each a name of 1 to 64 and a value of 1 to 256 letters, numbers, `_` and `-`, with the name starting with a letter or digit. Needs a JSON body. PostHog adds them as `$email_tags` to the email's sent, delivered, opened, clicked and bounced events. Break down by one with `properties.$email_tags.plan`.
 * @nullable
 */
export type SendEmailApiTags = { [key: string]: string } | null

export interface EmailAttachmentApi {
    /**
     * SHA-256 of a file uploaded through `POST /api/projects/{project_id}/messaging/attachments/uploads/`, as 64 lowercase hex characters.
     * @pattern ^[0-9a-f]{64}$
     */
    sha256: string
    /**
     * File name the recipient sees, such as `invoice.pdf`. No path and no line breaks. A file type mailbox providers block, such as `.exe`, is refused.
     * @maxLength 255
     */
    filename: string
    /**
     * MIME type of the file, such as `application/pdf`, with any parameters, such as `text/calendar; charset=utf-8; method=REQUEST`. Without it, the type follows from the file name. A `name` parameter is refused, because the file name comes from `filename`.
     * @maxLength 78
     */
    content_type?: string
    /**
     * Content ID that the HTML body references as `cid:<content_id>` to show the file inline, such as `logo`. Without `<` or `>`.
     * @maxLength 78
     */
    content_id?: string
}

export interface SendEmailApi {
    /** Email address of the recipient. */
    to: string
    /** Data for the template's Liquid placeholders, available as `variables`. For example `{"reset_link": "https://..."}` fills `{{ variables.reset_link }}`. */
    message_data?: SendEmailApiMessageData
    /** ID of the email template to send. The template must be made transactional first. Send either `template_id` or `template_key`. */
    template_id?: string
    /**
     * Names an email whose content your code rendered, such as `order-shipped`, so its metrics, logs and status group under it. Letters, numbers, hyphens (-) and underscores (_) only, at most 256 characters. Send it with `subject` and `html` or `text`. PostHog sends the content as is and never stores it as a template.
     * @maxLength 256
     * @pattern ^[a-zA-Z0-9_-]+$
     */
    template_key?: string
    /**
     * Distinct ID the email's engagement events (sent, delivered, opened, clicked, bounced) are captured under. Defaults to the recipient's email address. The events join the person who has this ID, or start a new person when nobody has it. No events are captured when the project's engagement events setting is off, or when `tracking` or `capture_engagement` turns engagement off for a send with `template_key`. The template can't read the person's properties, so pass everything it needs in `message_data`.
     * @maxLength 400
     * @nullable
     */
    distinct_id?: string | null
    /** Subject of the email your code rendered. */
    subject?: string
    /** HTML body of the email your code rendered, at most 5 MiB as UTF-8. */
    html?: string
    /** Plain text body of the email your code rendered, at most 5 MiB as UTF-8. Without it, PostHog derives the text from `html`. */
    text?: string
    /**
     * Addresses replies to the email your code rendered go to. The PostHog test sender ignores them and says so in the response's `warnings`.
     * @maxItems 10
     */
    reply_to?: string[]
    /** Addresses that get a visible copy of the email your code rendered: one address, or a list of up to 10. Each is a bare address such as `jane@example.com`, with no name. Doesn't apply to a send with `template_id`, which refuses any address here. */
    cc?: string | string[] | null
    /** Addresses that get a hidden copy of the email your code rendered: one address, or a list of up to 10. Each is a bare address such as `jane@example.com`, with no name. Doesn't apply to a send with `template_id`, which refuses any address here. */
    bcc?: string | string[] | null
    /**
     * Files attached to the email your code rendered: up to 10, each uploaded first through `POST /api/projects/{project_id}/messaging/attachments/uploads/` and named here by its SHA-256. The whole email can be at most 40 MB after Base64 encoding, about 29 MB of files. File types mailbox providers block, such as `.exe`, are refused. Doesn't apply to a send with `template_id`, which refuses any file here.
     * @maxItems 10
     * @nullable
     */
    attachments?: EmailAttachmentApi[] | null
    /**
     * Deprecated: use `tracking.engagement`. Whether the engagement events (sent, delivered, opened, clicked, bounced) of the email your code rendered are captured as analytics events of the recipient. Defaults to true. A send with `tracking` can't also carry this field. A project whose admin turned engagement capture off captures nothing, whatever the send says.
     * @deprecated
     */
    capture_engagement?: boolean
    /** What PostHog tracks for the email your code rendered. `true` tracks opens and clicks and captures engagement events. `false` turns off all of it, now and for any kind of tracking added later. An object sets each kind on its own, and a kind it leaves out keeps its default. Without `clicks`, PostHog follows the matched template's `click_tracking_enabled` setting (unless the send marks `sensitive: true` on a non-sensitive template), and otherwise tracks clicks only when the email is not sensitive. Pass `tracking: true` or `tracking: { clicks: true }` to opt a sensitive email into click tracking, or `tracking: { clicks: false }` to keep links direct even if its matched template opted in. Click tracking on a sensitive email, with the project's workflow link tagging on, can also put the workflow run tag on its links to the sender's domain without a query. A link with `data-ph-no-track` keeps its own address, so an app link still opens the app. Click tracking needs open tracking. A project whose admin turned engagement capture off captures nothing, whatever the send says. The object form needs a JSON body. */
    tracking?: SendEmailApiTracking
    /**
     * Extra headers for the email your code rendered, as an object of name and value: up to 8 of `In-Reply-To`, `References`, `List-Unsubscribe`, `List-Unsubscribe-Post`, `List-Id` and your own `X-` headers. `X-PostHog-` and `X-SES-` are reserved. A header PostHog sets itself keeps PostHog's value.
     * @nullable
     */
    headers?: SendEmailApiHeaders
    /**
     * Tags for the email your code rendered, as an object of name and value, such as `{"plan": "pro"}`: up to 10, each a name of 1 to 64 and a value of 1 to 256 letters, numbers, `_` and `-`, with the name starting with a letter or digit. Needs a JSON body. PostHog adds them as `$email_tags` to the email's sent, delivered, opened, clicked and bounced events. Break down by one with `properties.$email_tags.plan`.
     * @nullable
     */
    tags?: SendEmailApiTags
    /**
     * When to send the email, as `YYYY-MM-DDThh:mm:ss.sss` followed by a UTC offset, such as `2026-11-20T09:00:00Z` or `2026-11-20T10:00:00+01:00`. Seconds and their fraction are optional. PostHog holds the email until then, at most 7 days after the request, and rounds a finer time up to the next millisecond. A time that has passed sends the email now. Leave it out or send null to send now. Send it once: a JSON body that repeats it keeps the last value, and a form body that repeats it gets a 400. Scheduling is on only in some projects so far, and a project without it refuses a time with a 400.
     * @nullable
     */
    scheduled_at?: string | null
    /** Mark the email as sensitive when it carries login links, reset tokens, or codes. Sensitive emails leave the subject off engagement events, turn click tracking off by default (unless the matched sensitive template opted in or `tracking` enables clicks), record only the site address of a clicked link when click tracking is on, and keep the content out of logs. With click tracking and the project's workflow link tagging on, a link to the sender's domain without a query can also get the workflow run tag, so its clicks can count as sessions, and PostHog adds no run tag to a link with a query. Pass `tracking: { clicks: false }` to keep links direct even on a sensitive template that opted in. Defaults to the matched template's setting, or true when no template matches. It can't be false when the matched template is sensitive. */
    sensitive?: boolean
    /**
     * Sender of the email your code rendered, as `security@example.com` or `Example <security@example.com>`, on a verified domain of the project. Without it, the email goes out from the project's default sender, or from its only verified sender when it has no default. A project with no verified sending domain can send from the PostHog test sender only when PostHog offers that sender to its organization, and then only to members of the organization. That sender ignores this field and says so in the response's `warnings`.
     * @maxLength 1024
     */
    from?: string
}

/**
 * * `sandbox_sender` - Sent from the PostHog test sender
 */
export type SendWarningCodeEnumApi = (typeof SendWarningCodeEnumApi)[keyof typeof SendWarningCodeEnumApi]

export const SendWarningCodeEnumApi = {
    SandboxSender: 'sandbox_sender',
} as const

export interface SendWarningApi {
    /** What the warning is about. `sandbox_sender`: the email goes out from the PostHog test sender because the project has no verified sending domain, so it only reaches members of the organization.
     *
     * * `sandbox_sender` - Sent from the PostHog test sender */
    code: SendWarningCodeEnumApi
    /** What happened and what to do next, in words a person can read. */
    message: string
    /** Absolute URL of the page where the project verifies a sending domain: the page of its unverified sender when it has one, otherwise the page that adds a new one. */
    setup_url: string
    /** The next step for an AI agent that made the send: what to tell the user, and which PostHog MCP tool starts the domain setup. */
    agent_action: string
}

/**
 * * `queued` - Queued
 * * `scheduled` - Scheduled
 */
export type QueuedEmailStatusEnumApi = (typeof QueuedEmailStatusEnumApi)[keyof typeof QueuedEmailStatusEnumApi]

export const QueuedEmailStatusEnumApi = {
    Queued: 'queued',
    Scheduled: 'scheduled',
} as const

export interface SendTransactionalEmailResponseApi {
    /** ID of the queued send. Delivery and engagement are reported against the template asynchronously. */
    message_id: string
    /** True when an earlier request with the same `Idempotency-Key` already queued this email. No new email was sent, and `message_id` is the earlier send's ID. */
    replayed: boolean
    /** Things the caller should act on although the email was queued. Left out when there are none. */
    warnings?: SendWarningApi[]
    /** Only in the answer to a request with `scheduled_at`. `scheduled`: the email waits for `scheduled_at`. `queued`: the time had passed, so the email goes out now.
     *
     * * `queued` - Queued
     * * `scheduled` - Scheduled */
    status?: QueuedEmailStatusEnumApi
    /**
     * Only in the answer to a request with `scheduled_at`. The time the email waits for, to the millisecond, or null when the time had passed and the email goes out now. A retry with the same `Idempotency-Key` answers the first request's time.
     * @nullable
     */
    scheduled_at?: string | null
}

/**
 * Values for the template's {{ variables.* }} placeholders, keyed by variable name.
 */
export type SendPushApiMessageData = { [key: string]: unknown }

export interface SendPushApi {
    /** ID of a push template made transactional, which holds the notification's title, body and push channels. */
    template_id: string
    /**
     * Distinct ID of the person to notify. The notification goes to every device this person registered for the template's push channels. A person with no registered device gets nothing, and the send shows as skipped in the template's sends. The template can't read the person's properties, so pass everything it needs in `message_data`.
     * @maxLength 400
     */
    distinct_id: string
    /** Values for the template's {{ variables.* }} placeholders, keyed by variable name. */
    message_data?: SendPushApiMessageData
    /**
     * Digest of the push template that a person reviewed before sending. The send is refused with the code `template_changed` when the template has changed since, and nothing is sent.
     * @maxLength 64
     */
    confirmed_digest?: string
}

export interface SendTransactionalPushResponseApi {
    /** ID of the queued send. Read whether it reached a device with GET /api/projects/{project_id}/messaging/pushes/{message_id}/. */
    message_id: string
    /** True when an earlier request with the same `Idempotency-Key` already queued this notification. No new notification was sent, and `message_id` is the earlier send's ID. */
    replayed: boolean
}

/**
 * Values for the template's {{ variables.* }} placeholders that every recipient shares, keyed by variable name. At most 256 KiB as JSON.
 */
export type SendPushBatchApiMessageData = { [key: string]: unknown }

/**
 * Values for this recipient's {{ variables.* }} placeholders, merged over the batch's `message_data`: a top-level key set here replaces the same key there.
 */
export type PushBatchRecipientApiMessageData = { [key: string]: unknown }

export interface PushBatchRecipientApi {
    /**
     * Distinct ID of the person to notify. The notification goes to every device this person registered for the template's push channels. A person with no registered device gets nothing, and the send shows as skipped in the template's sends.
     * @maxLength 400
     */
    distinct_id: string
    /** Values for this recipient's {{ variables.* }} placeholders, merged over the batch's `message_data`: a top-level key set here replaces the same key there. */
    message_data?: PushBatchRecipientApiMessageData
    /** A unique key for this recipient's notification, 1 to 255 visible ASCII characters, different for each recipient of the batch. Retrying with the same key and the same notification within 24 hours sends nothing new and returns the first send's `message_id`, also when the first send was a single send. */
    idempotency_key: string
}

export interface SendPushBatchApi {
    /** ID of a push template made transactional, which holds the notification's title, body and push channels. */
    template_id: string
    /** Values for the template's {{ variables.* }} placeholders that every recipient shares, keyed by variable name. At most 256 KiB as JSON. */
    message_data?: SendPushBatchApiMessageData
    /**
     * Who gets the notification: 1 to 100 people, each sent their own notification with its own `message_id`.
     * @maxItems 100
     */
    recipients: PushBatchRecipientApi[]
}

/**
 * * `queued` - Queued
 */
export type PushBatchResultStatusEnumApi =
    (typeof PushBatchResultStatusEnumApi)[keyof typeof PushBatchResultStatusEnumApi]

export const PushBatchResultStatusEnumApi = {
    Queued: 'queued',
} as const

export interface PushBatchErrorApi {
    /** Why this recipient's notification wasn't queued: `content_too_large`, `invalid_request`, `idempotency_key_reused`, `idempotency_key_in_flight`, `quota_limited`, `transactional_push_paused`, or `delivery_unavailable` when the push pipeline didn't confirm it, so it may still go out. */
    code: string
    /** What happened and what to do next, in words a person can read. */
    detail: string
    /** The HTTP status that goes with `code`: 429 for `quota_limited`, 409 for `idempotency_key_in_flight`, 422 for `idempotency_key_reused`, 503 for `delivery_unavailable`, and 400 for the others. The batch itself answers 200. */
    status: number
    /** True when sending it again with the same `idempotency_key` can succeed: `delivery_unavailable` and `idempotency_key_in_flight`. */
    retryable: boolean
}

export interface PushBatchResultApi {
    /** ID of this recipient's notification, the same for every send with its `idempotency_key`, also when the result is an error. */
    message_id: string
    /** `queued` when PostHog accepted the notification. It can still be skipped later, for example when the person has no registered device. Absent with `error`.
     *
     * * `queued` - Queued */
    status?: PushBatchResultStatusEnumApi
    /** True when an earlier request with the same `idempotency_key` already queued this notification, so no new one was sent. Absent with `error`. */
    replayed?: boolean
    /** Why this notification wasn't queued. Absent when it was. */
    error?: PushBatchErrorApi
}

export interface SendPushBatchResponseApi {
    /** One result per recipient, in the order of the request. */
    results: PushBatchResultApi[]
}

/**
 * * `scheduled` - Scheduled
 * * `queued` - Queued
 * * `failed` - Failed
 * * `sent` - Sent
 * * `delivered` - Delivered
 * * `bounced` - Bounced
 * * `complained` - Complained
 */
export type EmailSendStatusEnumApi = (typeof EmailSendStatusEnumApi)[keyof typeof EmailSendStatusEnumApi]

export const EmailSendStatusEnumApi = {
    Scheduled: 'scheduled',
    Queued: 'queued',
    Failed: 'failed',
    Sent: 'sent',
    Delivered: 'delivered',
    Bounced: 'bounced',
    Complained: 'complained',
} as const

export interface EmailStatusApi {
    /** The `message_id` that the send returned. */
    id: string
    /** What happened to the email. `scheduled` means it waits for the time it was scheduled for. `queued` means it waits to go out. `sent` means PostHog handed it to the email provider. `failed` means it was not sent, and `reason` says why. A rerun of the send can still move it to `sent`. `delivered` means the recipient's mail server accepted it. `bounced` and `complained` come later from the recipient's mail provider.
     *
     * * `scheduled` - Scheduled
     * * `queued` - Queued
     * * `failed` - Failed
     * * `sent` - Sent
     * * `delivered` - Delivered
     * * `bounced` - Bounced
     * * `complained` - Complained */
    status: EmailSendStatusEnumApi
    /** When PostHog accepted the send. */
    created_at: string
    /** When the email reached its current status. */
    status_at: string
    /**
     * Why a failed email was not sent, or the bounce type of a bounced email. A failed send has `provider_error`, or `provider_rejected` when the provider refused the email after it accepted the send. A skipped send has `recipient_suppressed`, `recipient_unreachable`, `recipient_opted_out`, `missing_recipient`, `sending_paused`, `sending_suspended` or `frequency_capped`. A send the API refused can also have `transactional_email_paused`, `sandbox_recipient_not_member` or `sender_not_verified`. A run that stopped before the send has `canceled`, `workflow_unavailable` or an error kind such as `timeout`, and more error kinds can be added. A bounce has `hard`, `soft` or `unknown`. Null otherwise.
     * @nullable
     */
    reason: string | null
}

export interface AttachmentUploadFileApi {
    /**
     * SHA-256 of the file's bytes, as 64 lowercase hex characters. PostHog stores the file under it.
     * @pattern ^[0-9a-f]{64}$
     */
    sha256: string
    /**
     * Size of the file in bytes.
     * @minimum 1
     */
    size: number
}

export interface AttachmentUploadsRequestApi {
    /**
     * The files one email will carry: 1 to 10, at most 40 MB after Base64 encoding, about 29 MB of files for the whole email.
     * @minItems 1
     * @maxItems 10
     */
    files: AttachmentUploadFileApi[]
}

/**
 * * `present` - Present
 * * `upload` - Upload
 */
export type AttachmentUploadStatusEnumApi =
    (typeof AttachmentUploadStatusEnumApi)[keyof typeof AttachmentUploadStatusEnumApi]

export const AttachmentUploadStatusEnumApi = {
    Present: 'present',
    Upload: 'upload',
} as const

/**
 * For an `upload` file: the headers to send with the bytes, exactly as given. The upload is refused if the bytes don't match the size or SHA-256.
 */
export type AttachmentUploadSlotApiHeaders = { [key: string]: string }

export interface AttachmentUploadSlotApi {
    /** SHA-256 of the file, as sent. */
    sha256: string
    /** `present` when PostHog already has the file and nothing needs uploading, `upload` when the file must be uploaded to `url` before the send.
     *
     * * `present` - Present
     * * `upload` - Upload */
    status: AttachmentUploadStatusEnumApi
    /** For a `present` file: when PostHog deletes it unless a send uses it before then. */
    expires_at?: string
    /** For an `upload` file: where to send the file's bytes, without your PostHog API key. */
    url?: string
    /** For an `upload` file: the HTTP method, `PUT`. */
    method?: string
    /** For an `upload` file: the headers to send with the bytes, exactly as given. The upload is refused if the bytes don't match the size or SHA-256. */
    headers?: AttachmentUploadSlotApiHeaders
    /** For an `upload` file: when `url` stops accepting the upload. */
    url_expires_at?: string
}

export interface AttachmentUploadsResponseApi {
    /** One answer per requested file, in request order. */
    files: AttachmentUploadSlotApi[]
}

/**
 * Topic key to `false` to opt the recipient out of that topic, or `true` to opt them back in. Opting back in to one marketing topic after an all-marketing opt-out lifts that opt-out, so `all_marketing` becomes `true`, and keeps the other marketing topics opted out. Topics you leave out keep their current choice.
 */
export type SetPreferencesApiTopics = { [key: string]: boolean }

export interface SetPreferencesApi {
    /**
     * The recipient's email address, exactly as Workflows sends to it. Matching is exact, so `Jane@example.com` and `jane@example.com` are two recipients.
     * @maxLength 512
     */
    identifier: string
    /** `false` opts the recipient out of every marketing topic. `true` lifts that opt-out. Applied before `topics`. */
    all_marketing?: boolean
    /** Topic key to `false` to opt the recipient out of that topic, or `true` to opt them back in. Opting back in to one marketing topic after an all-marketing opt-out lifts that opt-out, so `all_marketing` becomes `true`, and keeps the other marketing topics opted out. Topics you leave out keep their current choice. */
    topics?: SetPreferencesApiTopics
}

/**
 * Topic key to `false` (opted out) or `true` (opted in), for every topic the recipient chose. A topic without a choice is not listed.
 */
export type TopicPreferencesApiTopics = { [key: string]: boolean }

export interface TopicPreferencesApi {
    /** The recipient the preferences belong to. */
    identifier: string
    /**
     * `false` when the recipient opted out of all marketing, `true` when they opted back in, `null` when they never chose.
     * @nullable
     */
    all_marketing: boolean | null
    /** Topic key to `false` (opted out) or `true` (opted in), for every topic the recipient chose. A topic without a choice is not listed. */
    topics: TopicPreferencesApiTopics
}

/**
 * * `sending` - Sending
 * * `sent` - Sent
 * * `not_sent` - Not sent
 * * `failed` - Failed
 */
export type PushSendStatusEnumApi = (typeof PushSendStatusEnumApi)[keyof typeof PushSendStatusEnumApi]

export const PushSendStatusEnumApi = {
    Sending: 'sending',
    Sent: 'sent',
    NotSent: 'not_sent',
    Failed: 'failed',
} as const

/**
 * * `no_person` - No person
 * * `no_device` - No device
 * * `integration_error` - Integration error
 * * `provider_error` - Provider error
 * * `canceled` - Canceled
 * * `error` - Error
 * * `unknown` - Unknown
 */
export type PushStatusReasonEnumApi = (typeof PushStatusReasonEnumApi)[keyof typeof PushStatusReasonEnumApi]

export const PushStatusReasonEnumApi = {
    NoPerson: 'no_person',
    NoDevice: 'no_device',
    IntegrationError: 'integration_error',
    ProviderError: 'provider_error',
    Canceled: 'canceled',
    Error: 'error',
    Unknown: 'unknown',
} as const

export interface PushStatusApi {
    /** The `message_id` that the send returned. */
    id: string
    /** What happened to the push notification. `sending` means it is still going out, or that it finished in the last minute and PostHog hasn't recorded its outcome yet. `sent` means Apple or Google accepted it for at least one of the person's devices. `not_sent` means none of the person's devices got it, and `reason` says why. `failed` means the send stopped with an error.
     *
     * * `sending` - Sending
     * * `sent` - Sent
     * * `not_sent` - Not sent
     * * `failed` - Failed */
    status: PushSendStatusEnumApi
    /** When PostHog accepted the send. */
    created_at: string
    /** Why a push notification was not sent or failed. A not sent push has `no_device` when no device registered by its verified owner for the template's channels belongs to the `distinct_id`, including when no person has it, or every device token expired, or `unknown`. A failed push has `integration_error` when the Firebase or APNs integration is missing or needs reconnecting, `provider_error` when Apple or Google refused it, `canceled`, or `error`. Null while it is sending and once it was sent.
     *
     * * `no_person` - No person
     * * `no_device` - No device
     * * `integration_error` - Integration error
     * * `provider_error` - Provider error
     * * `canceled` - Canceled
     * * `error` - Error
     * * `unknown` - Unknown */
    reason: PushStatusReasonEnumApi | null
}

/**
 * * `marketing` - Marketing
 * * `transactional` - Transactional
 */
export type MessageCategoryTypeEnumApi = (typeof MessageCategoryTypeEnumApi)[keyof typeof MessageCategoryTypeEnumApi]

export const MessageCategoryTypeEnumApi = {
    Marketing: 'marketing',
    Transactional: 'transactional',
} as const

export interface MessageCategoryApi {
    /** Category ID. Workflow message steps take it as `message_category_id`, and the opt-out of messages step takes it as its `category_id` input. */
    readonly id: string
    /**
     * Stable identifier for the category, unique within the project, for example `newsletter`. Opt-out lists and preference imports refer to categories by key. You can't change the key after creation.
     * @maxLength 64
     */
    key: string
    /**
     * Display name of the category, shown in the PostHog app.
     * @maxLength 128
     */
    name: string
    /** Internal notes about which messages belong to this category. Recipients don't see it. */
    description?: string
    /** Description that recipients see next to the category on the preferences page. */
    public_description?: string
    /** `marketing` (the default): recipients can opt out of it, and sends skip recipients who did. `transactional`: for messages a recipient must get, such as receipts or password resets. Sends ignore opt-outs, and the category doesn't appear on the preferences page. Set `message_category_type` on a workflow message step to the type of its category.
     *
     * * `marketing` - Marketing
     * * `transactional` - Transactional */
    category_type?: MessageCategoryTypeEnumApi
    /** When the category was created. */
    readonly created_at: string
    /** When the category was last changed. */
    readonly updated_at: string
    /**
     * ID of the user who created the category. Null when the user no longer exists.
     * @nullable
     */
    readonly created_by: number | null
    /** Set to true to archive the category. Archived categories don't appear in lists. */
    deleted?: boolean
}

export interface PaginatedMessageCategoryListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: MessageCategoryApi[]
}

export interface PatchedMessageCategoryApi {
    /** Category ID. Workflow message steps take it as `message_category_id`, and the opt-out of messages step takes it as its `category_id` input. */
    readonly id?: string
    /**
     * Stable identifier for the category, unique within the project, for example `newsletter`. Opt-out lists and preference imports refer to categories by key. You can't change the key after creation.
     * @maxLength 64
     */
    key?: string
    /**
     * Display name of the category, shown in the PostHog app.
     * @maxLength 128
     */
    name?: string
    /** Internal notes about which messages belong to this category. Recipients don't see it. */
    description?: string
    /** Description that recipients see next to the category on the preferences page. */
    public_description?: string
    /** `marketing` (the default): recipients can opt out of it, and sends skip recipients who did. `transactional`: for messages a recipient must get, such as receipts or password resets. Sends ignore opt-outs, and the category doesn't appear on the preferences page. Set `message_category_type` on a workflow message step to the type of its category.
     *
     * * `marketing` - Marketing
     * * `transactional` - Transactional */
    category_type?: MessageCategoryTypeEnumApi
    /** When the category was created. */
    readonly created_at?: string
    /** When the category was last changed. */
    readonly updated_at?: string
    /**
     * ID of the user who created the category. Null when the user no longer exists.
     * @nullable
     */
    readonly created_by?: number | null
    /** Set to true to archive the category. Archived categories don't appear in lists. */
    deleted?: boolean
}

export interface AddOptOutRequestApi {
    /**
     * The recipient identifier to opt out (e.g. email address).
     * @maxLength 512
     */
    identifier: string
    /** Optional message category key. If omitted, the recipient is opted out of all marketing messages. */
    category_key?: string
}

export interface MessagePreferencesApi {
    /** Server-assigned UUID for this recipient's preference record. */
    readonly id: string
    /** The recipient identifier (e.g. email address). */
    identifier: string
    /** When the preference was last updated. */
    updated_at: string
    /** Map of category ID to preference status (`OPTED_IN`, `OPTED_OUT` or `NO_PREFERENCE`). The reserved `$all` key covers every marketing message. */
    preferences: unknown
}

export interface BulkOptOutEntryApi {
    /**
     * The recipient identifier to opt out (e.g. email address).
     * @maxLength 512
     */
    identifier: string
    /** Message category key for this recipient. Overrides the request-level category_key. */
    category_key?: string
}

export interface BulkAddOptOutsRequestApi {
    /** Recipients to opt out, at most 1000 per request. */
    opt_outs: BulkOptOutEntryApi[]
    /** Message category key applied to entries without their own. If omitted, recipients are opted out of all marketing messages. */
    category_key?: string
}

export interface BulkAddOptOutsResultApi {
    /** Number of opt-out entries received. */
    total: number
    /** Number of recipient and category pairs recorded as opted out. */
    opted_out: number
    /** Number of entries skipped because their category_key doesn't exist. */
    skipped: number
    /** The first few entry-level problems, so the caller can fix their list. */
    errors: string[]
}

export interface MessagingErrorApi {
    /** Human-readable description of what went wrong. */
    error: string
}

export interface GenerateLinkRequestApi {
    /**
     * Recipient to generate the link for. Defaults to the requesting user's own email address.
     * @maxLength 512
     */
    recipient?: string
}

export interface PreferencesLinkApi {
    /** Token-gated URL where the recipient can manage their preferences. */
    preferences_url: string
}

/**
 * OpenAPI shape for the paginated opt-outs response, so the generated clients get the
 * {count, next, previous, results} envelope instead of an untyped object.
 */
export interface PaginatedOptOutsApi {
    /** Total number of opted-out recipients for the category. */
    count: number
    /**
     * URL for the next page, or null on the last page.
     * @nullable
     */
    next: string | null
    /**
     * URL for the previous page, or null on the first page.
     * @nullable
     */
    previous: string | null
    results: MessagePreferencesApi[]
}

export interface RemoveOptOutRequestApi {
    /**
     * The recipient identifier to opt back in (e.g. email address).
     * @maxLength 512
     */
    identifier: string
    /** Optional message category key. If omitted, the recipient is opted back in to all marketing messages. */
    category_key?: string
}

export interface WebhookUrlApi {
    /** URL to register in Customer.io so it posts subscription changes to PostHog. */
    url: string
}

/**
 * The settings the run started with, by setting key.
 */
export type ProviderImportRunApiSettings = { [key: string]: string }

/**
 * * `customerio` - Customer.io
 * * `resend` - Resend
 * * `postmark` - Postmark
 * * `sendgrid` - SendGrid
 * * `mailgun` - Mailgun
 * * `mailchimp` - Mailchimp
 * * `loops` - Loops
 */
export type ImportProviderKeyEnumApi = (typeof ImportProviderKeyEnumApi)[keyof typeof ImportProviderKeyEnumApi]

export const ImportProviderKeyEnumApi = {
    Customerio: 'customerio',
    Resend: 'resend',
    Postmark: 'postmark',
    Sendgrid: 'sendgrid',
    Mailgun: 'mailgun',
    Mailchimp: 'mailchimp',
    Loops: 'loops',
} as const

/**
 * * `queued` - Waiting to start
 * * `running` - Importing
 * * `completed` - Imported
 * * `failed` - Failed
 */
export type ProviderImportStatusEnumApi = (typeof ProviderImportStatusEnumApi)[keyof typeof ProviderImportStatusEnumApi]

export const ProviderImportStatusEnumApi = {
    Queued: 'queued',
    Running: 'running',
    Completed: 'completed',
    Failed: 'failed',
} as const

/**
 * * `pending` - Not started
 * * `running` - Importing
 * * `completed` - Imported
 * * `failed` - Failed
 */
export type ImportStepStatusEnumApi = (typeof ImportStepStatusEnumApi)[keyof typeof ImportStepStatusEnumApi]

export const ImportStepStatusEnumApi = {
    Pending: 'pending',
    Running: 'running',
    Completed: 'completed',
    Failed: 'failed',
} as const

export interface ImportStepCountApi {
    /** What the step counted, for example `complained`. */
    key: string
    /** Display text for the count, including what it means for sends. */
    label: string
    /** The count so far. */
    value: number
}

/**
 * * `created` - Created
 * * `skipped` - Left as it is
 * * `failed` - Failed
 * * `listed` - Listed
 */
export type ImportItemStatusEnumApi = (typeof ImportItemStatusEnumApi)[keyof typeof ImportItemStatusEnumApi]

export const ImportItemStatusEnumApi = {
    Created: 'created',
    Skipped: 'skipped',
    Failed: 'failed',
    Listed: 'listed',
} as const

export interface ImportStepItemApi {
    /** The object's name, for example a template name or a domain. */
    label: string
    /** `created` when the step made it, `skipped` when it already existed and stayed as it was, `failed` when it could not be made, `listed` when the step only reports it.
     *
     * * `created` - Created
     * * `skipped` - Left as it is
     * * `failed` - Failed
     * * `listed` - Listed */
    status: ImportItemStatusEnumApi
    /**
     * Where to open the object in PostHog, as an app path.
     * @nullable
     */
    url: string | null
    /** What to review, or what did not carry over exactly. */
    notes: string[]
}

export interface ImportStepProgressApi {
    /** Step key, for example `suppressions`. */
    key: string
    /** Display name of the step. */
    label: string
    /** `pending` until the step starts, `running` while it imports or waits to retry, then `completed` or `failed`.
     *
     * * `pending` - Not started
     * * `running` - Importing
     * * `completed` - Imported
     * * `failed` - Failed */
    status: ImportStepStatusEnumApi
    /** How many records the step read from the provider so far. */
    processed: number
    /** How many records the step added or updated in PostHog so far. Records that already existed and need no change may not count. */
    imported: number
    /** Problems with single records that did not fail the step. */
    warnings: string[]
    /**
     * The error from the step's most recent failed attempt. A running step retries after an error; a failed step stopped.
     * @nullable
     */
    last_error: string | null
    /** A breakdown of what the step did. Only counts above zero appear. */
    counts: ImportStepCountApi[]
    /** The objects the step handled, with anything to review. Always empty in the list of runs; get the run for them. */
    items: ImportStepItemApi[]
    /** How many more warnings there were than `warnings` holds. */
    warnings_omitted: number
    /** How many more objects there were than `items` holds. In the list of runs, this counts every object. */
    items_omitted: number
    /**
     * While the step runs, about how many records it reads in all, when an earlier step of the run read the same records. Null otherwise.
     * @nullable
     */
    total: number | null
    /**
     * While the step runs, an estimate of the seconds it needs to read the rest of `total`, from its pace so far. Null until the step has a pace and a total.
     * @nullable
     */
    seconds_left: number | null
    /** True when the step completed without reading anything, because the key can't read it. `warnings` says why. */
    skipped: boolean
}

export interface ProviderImportRunApi {
    /** Import run ID. */
    id: string
    /** The provider the run imports from.
     *
     * * `customerio` - Customer.io
     * * `resend` - Resend
     * * `postmark` - Postmark
     * * `sendgrid` - SendGrid
     * * `mailgun` - Mailgun
     * * `mailchimp` - Mailchimp
     * * `loops` - Loops */
    provider: ImportProviderKeyEnumApi
    /** `queued` until the first step starts, `running`, then `completed` when every step completed or `failed` when any step failed.
     *
     * * `queued` - Waiting to start
     * * `running` - Importing
     * * `completed` - Imported
     * * `failed` - Failed */
    status: ProviderImportStatusEnumApi
    /** Progress of each selected step, in run order. */
    steps: ImportStepProgressApi[]
    /** When the run was requested. */
    created_at: string
    /**
     * When the first step started.
     * @nullable
     */
    started_at: string | null
    /**
     * When the last step ended.
     * @nullable
     */
    finished_at: string | null
    /** The settings the run started with, by setting key. */
    settings: ProviderImportRunApiSettings
}

/**
 * Values for the provider's `settings`, by setting key, from the `providers` endpoint. A setting with a null `default` is required, such as Mailgun's `region`.
 */
export type StartProviderImportApiSettings = { [key: string]: string }

export interface StartProviderImportApi {
    /** The provider to import from.
     *
     * * `customerio` - Customer.io
     * * `resend` - Resend
     * * `postmark` - Postmark
     * * `sendgrid` - SendGrid
     * * `mailgun` - Mailgun
     * * `mailchimp` - Mailchimp
     * * `loops` - Loops */
    provider: ImportProviderKeyEnumApi
    /**
     * Keys of the steps to run, from the `providers` endpoint. They run in the provider's order, whatever order you send.
     * @minItems 1
     * @items.maxLength 64
     */
    steps: string[]
    /**
     * The provider's API key. For Customer.io, an App API key: leave it out to reuse the stored key. For Resend, a full access key. For Postmark, a server token or the account token. For SendGrid, a key with read access to the selected steps. For Mailgun, an account key that can read suppressions. For Mailchimp, a Marketing API key ending in its data center, such as -us21. For Loops, an API key. PostHog deletes a Resend, Postmark, SendGrid, Mailgun, Mailchimp or Loops key when the run ends, so send it every time.
     * @maxLength 512
     */
    api_key?: string
    /** Values for the provider's `settings`, by setting key, from the `providers` endpoint. A setting with a null `default` is required, such as Mailgun's `region`. */
    settings?: StartProviderImportApiSettings
}

/**
 * The same `settings` you'd start the import with, such as Mailgun's `region`.
 */
export type CheckDomainSetupApiSettings = { [key: string]: string }

export interface CheckDomainSetupApi {
    /** The provider to import from.
     *
     * * `customerio` - Customer.io
     * * `resend` - Resend
     * * `postmark` - Postmark
     * * `sendgrid` - SendGrid
     * * `mailgun` - Mailgun
     * * `mailchimp` - Mailchimp
     * * `loops` - Loops */
    provider: ImportProviderKeyEnumApi
    /**
     * The provider's API key, the same one you'd start the import with. It isn't stored.
     * @maxLength 512
     */
    api_key: string
    /** The same `settings` you'd start the import with, such as Mailgun's `region`. */
    settings?: CheckDomainSetupApiSettings
}

export interface DomainSetupCheckApi {
    /** Domains the Add sending domains step would add, in the order it adds them. */
    fits: string[]
    /** Domains the step would leave out, because the organization reached its limit of domains waiting for verification. Add them once a domain verifies. */
    wont_fit: string[]
    /** How many more domains the organization can add before its domains waiting for verification reach the limit. */
    unverified_slots_left: number
    /** How many domains an organization can have waiting for verification at a time. */
    unverified_limit: number
    /** False when the check ran out of time before it read every domain from the provider, so the lists may be missing some. The import still checks each one. */
    checked_all: boolean
}

export interface ImportStepOptionApi {
    /** Step key to send in `steps` when starting an import, for example `suppressions`. */
    key: string
    /** Display name of the step. */
    label: string
    /** What the step imports and where it lands in PostHog. */
    description: string
    /** Whether the step changes more than imported data, such as adding sending domains. Leave it out unless the person asks for it. */
    opt_in: boolean
    /** Keys of the steps that must be selected too for this one to run, such as `contacts`. Often empty. */
    needs: string[]
    /** Whether the step creates or updates people. Each of those counts as one event on the bill. */
    counts_as_events: boolean
}

export interface ImportSettingChoiceApi {
    /** Value to send for this setting when starting an import. */
    value: string
    /** Display name of the choice. */
    label: string
}

export interface ImportSettingOptionApi {
    /** Setting key to use in `settings` when starting an import, such as `region`. */
    key: string
    /** Display name of the setting. */
    label: string
    /** What the setting changes, and how to choose. */
    help: string
    /** The values the setting accepts. */
    choices: ImportSettingChoiceApi[]
    /**
     * The value used when the request leaves this setting out. Null means it's required.
     * @nullable
     */
    default: string | null
}

export interface ImportProviderOptionApi {
    /** Provider key to send when starting an import.
     *
     * * `customerio` - Customer.io
     * * `resend` - Resend
     * * `postmark` - Postmark
     * * `sendgrid` - SendGrid
     * * `mailgun` - Mailgun
     * * `mailchimp` - Mailchimp
     * * `loops` - Loops */
    key: ImportProviderKeyEnumApi
    /** Display name of the provider. */
    label: string
    /** What the provider can import, in the order the steps run. */
    steps: ImportStepOptionApi[]
    /** Whether PostHog stores the API key for later imports. When false, PostHog deletes the key when the run ends, so each import needs it again. */
    retains_credentials: boolean
    /** Display name of the API key this provider asks for. */
    api_key_label: string
    /** What kind of key to create, and how PostHog handles it. */
    api_key_help: string
    /**
     * The page in the provider's app where the person can create the key.
     * @nullable
     */
    api_key_url: string | null
    /** What the import can't bring over. Empty when there is nothing to say. */
    not_imported: string
    /** What the person does once the import has finished, in order. */
    next_steps: string[]
    /** Choices to make before starting an import, such as Mailgun's region. Often empty. */
    settings: ImportSettingOptionApi[]
}

/**
 * Supabase email action type (such as `signup` or `recovery`) to the transactional message template that sends it. An auth email with no template fails in Supabase.
 */
export type SupabaseAuthEmailSettingsApiTemplates = { [key: string]: string }

/**
 * * `signup` - Confirm sign up
 * * `invite` - Invite user
 * * `magiclink` - Magic link
 * * `email` - Email sign-in code
 * * `recovery` - Reset password
 * * `email_change` - Change email address
 * * `reauthentication` - Reauthentication
 * * `password_changed_notification` - Password changed
 * * `email_changed_notification` - Email address changed
 * * `phone_changed_notification` - Phone number changed
 * * `identity_linked_notification` - Sign-in method linked
 * * `identity_unlinked_notification` - Sign-in method removed
 * * `mfa_factor_enrolled_notification` - MFA method added
 * * `mfa_factor_unenrolled_notification` - MFA method removed
 */
export type SupabaseEmailActionTypeEnumApi =
    (typeof SupabaseEmailActionTypeEnumApi)[keyof typeof SupabaseEmailActionTypeEnumApi]

export const SupabaseEmailActionTypeEnumApi = {
    Signup: 'signup',
    Invite: 'invite',
    Magiclink: 'magiclink',
    Email: 'email',
    Recovery: 'recovery',
    EmailChange: 'email_change',
    Reauthentication: 'reauthentication',
    PasswordChangedNotification: 'password_changed_notification',
    EmailChangedNotification: 'email_changed_notification',
    PhoneChangedNotification: 'phone_changed_notification',
    IdentityLinkedNotification: 'identity_linked_notification',
    IdentityUnlinkedNotification: 'identity_unlinked_notification',
    MfaFactorEnrolledNotification: 'mfa_factor_enrolled_notification',
    MfaFactorUnenrolledNotification: 'mfa_factor_unenrolled_notification',
} as const

export interface SupabaseEmailTypeApi {
    /** The `email_action_type` Supabase sends for this email.
     *
     * * `signup` - Confirm sign up
     * * `invite` - Invite user
     * * `magiclink` - Magic link
     * * `email` - Email sign-in code
     * * `recovery` - Reset password
     * * `email_change` - Change email address
     * * `reauthentication` - Reauthentication
     * * `password_changed_notification` - Password changed
     * * `email_changed_notification` - Email address changed
     * * `phone_changed_notification` - Phone number changed
     * * `identity_linked_notification` - Sign-in method linked
     * * `identity_unlinked_notification` - Sign-in method removed
     * * `mfa_factor_enrolled_notification` - MFA method added
     * * `mfa_factor_unenrolled_notification` - MFA method removed */
    value: SupabaseEmailActionTypeEnumApi
    /** What the email is for, in words a person reads. */
    label: string
    /** Whether creating starter templates makes a template for this email. */
    has_starter_template: boolean
}

export interface SupabaseAuthEmailSettingsApi {
    /** The Supabase project URL, such as https://abcdefgh.supabase.co. Confirmation links point at its /auth/v1/verify endpoint. */
    supabase_url: string
    /** Whether a Send Email Hook secret is stored. The secret itself is never returned. */
    has_hook_secret: boolean
    /** Supabase email action type (such as `signup` or `recovery`) to the transactional message template that sends it. An auth email with no template fails in Supabase. */
    templates: SupabaseAuthEmailSettingsApiTemplates
    /** The URL to paste into Supabase as the HTTPS endpoint of the Send Email Hook. */
    hook_url: string
    /** Every email Supabase can send through the hook, core auth emails first. */
    email_types: SupabaseEmailTypeApi[]
}

/**
 * Supabase email action type to the id of the email template that sends it. Each template must be transactional and marked sensitive. This replaces the whole mapping: include every type to keep, and leave a type out to unmap it. A core auth email with no template fails in Supabase, and a notification with no template is skipped. Valid action types: signup, invite, magiclink, email, recovery, email_change, reauthentication, password_changed_notification, email_changed_notification, phone_changed_notification, identity_linked_notification, identity_unlinked_notification, mfa_factor_enrolled_notification, mfa_factor_unenrolled_notification.
 */
export type PatchedSupabaseAuthEmailSettingsUpdateApiTemplates = { [key: string]: string }

export interface PatchedSupabaseAuthEmailSettingsUpdateApi {
    /**
     * The Supabase project URL, such as https://abcdefgh.supabase.co, from the project's API settings in the Supabase dashboard. It must use https.
     * @maxLength 200
     */
    supabase_url?: string
    /**
     * The Send Email Hook secret, starting with v1,whsec_. Supabase generates it under Authentication, Hooks, Send Email hook. Leave it out to keep the stored secret.
     * @maxLength 500
     */
    hook_secret?: string
    /** Supabase email action type to the id of the email template that sends it. Each template must be transactional and marked sensitive. This replaces the whole mapping: include every type to keep, and leave a type out to unmap it. A core auth email with no template fails in Supabase, and a notification with no template is skipped. Valid action types: signup, invite, magiclink, email, recovery, email_change, reauthentication, password_changed_notification, email_changed_notification, phone_changed_notification, identity_linked_notification, identity_unlinked_notification, mfa_factor_enrolled_notification, mfa_factor_unenrolled_notification. */
    templates?: PatchedSupabaseAuthEmailSettingsUpdateApiTemplates
}

export interface AddSuppressionRequestApi {
    /**
     * The email address to suppress. Will not receive any messages until removed.
     * @maxLength 512
     */
    identifier: string
}

/**
 * * `BOUNCE` - Bounce
 * * `MANUAL` - Manual
 * * `COMPLAINT` - Complaint
 */
export type SuppressionSourceEnumApi = (typeof SuppressionSourceEnumApi)[keyof typeof SuppressionSourceEnumApi]

export const SuppressionSourceEnumApi = {
    Bounce: 'BOUNCE',
    Manual: 'MANUAL',
    Complaint: 'COMPLAINT',
} as const

export interface MessageSuppressionApi {
    /** Server-assigned UUID for this suppression entry. */
    readonly id: string
    /** Normalized recipient email address. Suppression is keyed on this value, per team. */
    readonly identifier: string
    /** How the entry landed on the list: `BOUNCE` for automatic (bounce-driven), `COMPLAINT` for automatic (the recipient reported a message as spam), `MANUAL` for user-added via the UI/API.
     *
     * * `BOUNCE` - Bounce
     * * `MANUAL` - Manual
     * * `COMPLAINT` - Complaint */
    readonly source: SuppressionSourceEnumApi
    /**
     * Human-readable reason for the suppression (e.g. 'Auto-suppressed after 5 consecutive soft bounces').
     * @nullable
     */
    readonly reason: string | null
    /** Rolling count of consecutive soft bounces with no successful delivery in between. Reset to 0 on any successful delivery. Ignored for MANUAL entries. */
    readonly transient_bounce_count: number
    /**
     * Timestamp of the most recent bounce, if any.
     * @nullable
     */
    readonly last_bounce_at: string | null
    /**
     * SMTP diagnostic string from the most recent bounce (e.g. '550 5.1.1 user unknown'), kept for visibility.
     * @nullable
     */
    readonly last_bounce_diagnostic: string | null
    /** Whether the address is actively suppressed. A BOUNCE row can exist while still only counting bounces (suppressed=false) before it crosses the threshold. */
    readonly suppressed: boolean
    /**
     * Timestamp when the address was first suppressed.
     * @nullable
     */
    readonly suppressed_at: string | null
    /** When the row was first created (first bounce or manual add). */
    readonly created_at: string
    /** When the row was last touched by any write. */
    readonly updated_at: string
}

/**
 * * `bounce` - Bounce
 * * `complaint` - Complaint
 * * `manual` - Manual
 */
export type BulkSuppressionReasonEnumApi =
    (typeof BulkSuppressionReasonEnumApi)[keyof typeof BulkSuppressionReasonEnumApi]

export const BulkSuppressionReasonEnumApi = {
    Bounce: 'bounce',
    Complaint: 'complaint',
    Manual: 'manual',
} as const

export interface BulkSuppressionEntryApi {
    /**
     * The email address to suppress. Matched case-insensitively.
     * @maxLength 512
     */
    identifier: string
    /** Why the address is suppressed. `bounce` blocks every email, transactional included, because the address can't receive mail. `complaint` (the recipient reported spam) and `manual` block marketing email only. Defaults to `manual`.
     *
     * * `bounce` - Bounce
     * * `complaint` - Complaint
     * * `manual` - Manual */
    reason?: BulkSuppressionReasonEnumApi
}

export interface BulkAddSuppressionsRequestApi {
    /** Addresses to suppress, at most 1000 per request. */
    suppressions: BulkSuppressionEntryApi[]
}

export interface BulkAddSuppressionsResultApi {
    /** Number of distinct addresses received, after lowercasing. */
    total: number
    /** Number of addresses added to the suppression list. */
    created: number
    /** Number of addresses that already had an entry. A manual entry or a spam complaint keeps its reason. A `bounce` also makes an entry block transactional email, unless someone removed it from the list. */
    already_present: number
}

export interface BulkRemoveSuppressionsRequestApi {
    /**
     * The email addresses to remove, at most 100 per request.
     * @minItems 1
     * @maxItems 100
     * @items.maxLength 512
     */
    identifiers: string[]
    /** Set to true to remove addresses that are suppressed because the recipient reported a message as spam. Mailing them again can hurt your sender reputation. Without it, a request that includes one removes nothing and returns 400. */
    confirm_complaints?: boolean
}

export interface BulkRemoveSuppressionsResponseApi {
    /** Addresses removed from the suppression list. */
    removed: string[]
    /** Addresses that were not on the suppression list. */
    not_found: string[]
}

export interface RemoveSuppressionRequestApi {
    /**
     * The email address to remove.
     * @maxLength 512
     */
    identifier: string
    /** Set to true to remove addresses that are suppressed because the recipient reported a message as spam. Mailing them again can hurt your sender reputation. Without it, a request that includes one removes nothing and returns 400. */
    confirm_complaints?: boolean
}

/**
 * OpenAPI shape for the paginated suppressions response. Declared so drf-spectacular emits
 * the {count, next, previous, results} envelope on the generated client, rather than a bare
 * array — which the frontend actually receives at runtime.
 */
export interface PaginatedMessageSuppressionApi {
    /** Total number of suppressed recipients for the team. */
    count: number
    /**
     * URL for the next page, or null on the last page.
     * @nullable
     */
    next: string | null
    /**
     * URL for the previous page, or null on the first page.
     * @nullable
     */
    previous: string | null
    results: MessageSuppressionApi[]
}

/**
 * * `liquid` - liquid
 */
export type MessageTemplateContentTemplatingEnumApi =
    (typeof MessageTemplateContentTemplatingEnumApi)[keyof typeof MessageTemplateContentTemplatingEnumApi]

export const MessageTemplateContentTemplatingEnumApi = {
    Liquid: 'liquid',
} as const

export interface EmailTemplateSenderApi {
    /**
     * Address to send from instead of the sender's own. Must be on the sender's verified domain. Supports Liquid templating. Leave out or empty to use the sender's address.
     * @maxLength 254
     */
    email?: string
    /** Sender name shown in the inbox instead of the sender's own. Supports Liquid templating. Leave out or empty to use the sender's name. */
    name?: string
    /** ID of the project's email sender integration that sends this email. Transactional sends need a verified sender. */
    integrationId: number
}

/**
 * Highest htmlID suffix per element type, e.g. {"u_row": 1, "u_content_text": 2}.
 */
export type EmailTemplateApiDesignCounters = { [key: string]: unknown }

export type EmailTemplateApiDesignBodyRowsItem = { [key: string]: unknown }

export type EmailTemplateApiDesignBodyHeadersItem = { [key: string]: unknown }

export type EmailTemplateApiDesignBodyFootersItem = { [key: string]: unknown }

/**
 * Body-level settings: backgroundColor, contentWidth ('600px'), fontFamily, textColor.
 */
export type EmailTemplateApiDesignBodyValues = { [key: string]: unknown }

export type EmailTemplateApiDesignBody = {
    /** Any unique string. */
    id?: string
    /** Rows of {id, cells, columns[{id, contents[{id, type, values}], values}], values}. */
    rows: EmailTemplateApiDesignBodyRowsItem[]
    headers?: EmailTemplateApiDesignBodyHeadersItem[]
    footers?: EmailTemplateApiDesignBodyFootersItem[]
    /** Body-level settings: backgroundColor, contentWidth ('600px'), fontFamily, textColor. */
    values?: EmailTemplateApiDesignBodyValues
    [key: string]: unknown
}

/**
 * Design JSON for PostHog's visual email editor — the authoring surface and source of truth. The server renders the sent email from it, and it opens as editable blocks in the editor. Full schema in the designing-email-templates skill.
 */
export type EmailTemplateApiDesign = {
    /** Highest htmlID suffix per element type, e.g. {"u_row": 1, "u_content_text": 2}. */
    counters?: EmailTemplateApiDesignCounters
    /** Design schema version, e.g. 16. */
    schemaVersion: number
    body: EmailTemplateApiDesignBody
    [key: string]: unknown
}

export interface EmailTemplateApi {
    /** Email subject line. Supports Liquid templating. Required in `content` for email-type templates. A `draft_content` may leave it blank until it is published. */
    subject?: string
    /** Plain-text fallback body for clients that can't render the email. */
    text?: string
    /** Preview text that most inboxes show after the subject. Supports Liquid templating. */
    preheader?: string
    /** Rendered email body — derived from the design at save time. The visual editor's save path supplies it directly; omit it otherwise. */
    html?: string
    /** Design JSON for PostHog's visual email editor — the authoring surface and source of truth. The server renders the sent email from it, and it opens as editable blocks in the editor. Full schema in the designing-email-templates skill. */
    design?: EmailTemplateApiDesign
    /** The sender a transactional template sends from. A template made transactional without one gets the sender it was made transactional with. */
    from?: EmailTemplateSenderApi
    /** Reply-to address for a transactional template. Separate several addresses with commas. Supports Liquid templating. Leave empty to use the sender's default reply-to. */
    replyTo?: string
}

/**
 * Custom key-value data delivered to the app. Values are strings and support Liquid templating.
 */
export type PushTemplateApiData = { [key: string]: string }

export interface PushTemplateApi {
    /**
     * Notification title. Supports Liquid templating, such as {{ variables.name }}. Required in `content` for push-type templates.
     * @maxLength 1000
     */
    title?: string
    /**
     * Notification body text. Supports Liquid templating. Required in `content` for push-type templates.
     * @maxLength 4000
     */
    body?: string
    /**
     * URL of an image to show in the notification. Supports Liquid templating.
     * @maxLength 2000
     */
    image?: string
    /**
     * Where a tap should take the person, such as myapp://orders/123 or a web URL. Sent to the app as the "link" key in the custom data. Supports Liquid templating.
     * @maxLength 2000
     */
    link?: string
    /**
     * IDs of the project's Firebase and APNs integrations to send through. Each person gets the notification on every device they registered with one of these apps.
     * @maxItems 20
     */
    channels?: number[]
    /** Custom key-value data delivered to the app. Values are strings and support Liquid templating. */
    data?: PushTemplateApiData
}

export interface MessageTemplateContentApi {
    /** Templating language for the email content. Always 'liquid' — Liquid tags pass through verbatim.
     *
     * * `liquid` - liquid */
    templating?: MessageTemplateContentTemplatingEnumApi
    /** Email message content. Replaced as a whole on update — send the complete object. */
    email?: EmailTemplateApi | null
    /** Push notification content, for push-type templates. Replaced as a whole on update — send the complete object. */
    push?: PushTemplateApi | null
}

/**
 * * `human` - Human
 * * `service_account` - Service account
 */
export type UserTypeEnumApi = (typeof UserTypeEnumApi)[keyof typeof UserTypeEnumApi]

export const UserTypeEnumApi = {
    Human: 'human',
    ServiceAccount: 'service_account',
} as const

/**
 * * `engineering` - Engineering
 * * `data` - Data
 * * `product` - Product Management
 * * `founder` - Founder
 * * `leadership` - Leadership
 * * `marketing` - Marketing
 * * `sales` - Sales / Success
 * * `student` - Student
 * * `other` - Other
 */
export type RoleAtOrganizationEnumApi = (typeof RoleAtOrganizationEnumApi)[keyof typeof RoleAtOrganizationEnumApi]

export const RoleAtOrganizationEnumApi = {
    Engineering: 'engineering',
    Data: 'data',
    Product: 'product',
    Founder: 'founder',
    Leadership: 'leadership',
    Marketing: 'marketing',
    Sales: 'sales',
    Student: 'student',
    Other: 'other',
} as const

export type BlankEnumApi = (typeof BlankEnumApi)[keyof typeof BlankEnumApi]

export const BlankEnumApi = {
    '': '',
} as const

/**
 * @nullable
 */
export type UserBasicApiHedgehogConfig = { [key: string]: unknown } | null

export interface UserBasicApi {
    readonly id: number
    readonly uuid: string
    /**
     * @maxLength 200
     * @nullable
     */
    distinct_id?: string | null
    /** Whether this user is a human or a service account.
     *
     * * `human` - Human
     * * `service_account` - Service account */
    readonly type: UserTypeEnumApi
    /** @maxLength 150 */
    first_name?: string
    /** @maxLength 150 */
    last_name?: string
    /** @maxLength 254 */
    email: string
    /** @nullable */
    is_email_verified?: boolean | null
    /** @nullable */
    readonly hedgehog_config: UserBasicApiHedgehogConfig
    role_at_organization?: RoleAtOrganizationEnumApi | BlankEnumApi | null
}

export interface MessageTemplateApi {
    readonly id: string
    /**
     * Human-readable template name shown in the library.
     * @maxLength 400
     */
    name: string
    /** What the template is for and when to use it. */
    description?: string
    /**
     * Tags for organizing templates, for example by team or use case. Tags are shared with the rest of the project. Omit to keep the current tags, send an empty list to remove them all.
     * @maxItems 10
     * @items.maxLength 255
     */
    tags?: string[]
    readonly created_at: string
    readonly updated_at: string
    /** Template content keyed by channel. Replaced as a whole on update, not merged. */
    content?: MessageTemplateContentApi
    readonly created_by: UserBasicApi
    /**
     * Message channel of the template: 'email' (the default) or 'push'.
     * @maxLength 24
     */
    type?: string
    /**
     * Message category ID to file the template under. Must belong to the same project.
     * @nullable
     */
    message_category?: string | null
    /** Soft-delete flag. Set true to remove the template from the library. */
    deleted?: boolean
    /** For emails that carry login codes, reset links or other secrets. PostHog keeps no copy of each sent email's body or filled-in subject, turns click tracking off by default, and records only the site address when click tracking is on. With click tracking and the project's workflow link tagging on, a link to the sender's domain without a query can also get the workflow run tag, so its clicks can count as sessions. PostHog adds no run tag to a link with a query. Can change at any time. */
    sensitive?: boolean
    /**
     * Whether links in emails sent from this template are rewritten to count clicks. Null uses the default: off when `sensitive` is true, on when `sensitive` is false. Set true to opt a sensitive template into click tracking, or false to turn click tracking off. Changing `sensitive` resets this to null unless `click_tracking_enabled` is sent in the same request.
     * @nullable
     */
    click_tracking_enabled?: boolean | null
    /**
     * The workflow that sends this template over the transactional email or push API. Null until the template is made transactional. Each content save writes a new version of it.
     * @nullable
     */
    readonly transactional_hog_flow_id: string | null
    /** Unpublished edits to a transactional template's content. Sends keep using `content`. Saving `content` publishes it and clears the draft. Set null to discard the draft. */
    draft_content?: MessageTemplateContentApi | null
    /** Whether the template has unpublished edits in `draft_content`. */
    readonly has_draft: boolean
}

export interface PaginatedMessageTemplateListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: MessageTemplateApi[]
}

export interface PatchedMessageTemplateApi {
    readonly id?: string
    /**
     * Human-readable template name shown in the library.
     * @maxLength 400
     */
    name?: string
    /** What the template is for and when to use it. */
    description?: string
    /**
     * Tags for organizing templates, for example by team or use case. Tags are shared with the rest of the project. Omit to keep the current tags, send an empty list to remove them all.
     * @maxItems 10
     * @items.maxLength 255
     */
    tags?: string[]
    readonly created_at?: string
    readonly updated_at?: string
    /** Template content keyed by channel. Replaced as a whole on update, not merged. */
    content?: MessageTemplateContentApi
    readonly created_by?: UserBasicApi
    /**
     * Message channel of the template: 'email' (the default) or 'push'.
     * @maxLength 24
     */
    type?: string
    /**
     * Message category ID to file the template under. Must belong to the same project.
     * @nullable
     */
    message_category?: string | null
    /** Soft-delete flag. Set true to remove the template from the library. */
    deleted?: boolean
    /** For emails that carry login codes, reset links or other secrets. PostHog keeps no copy of each sent email's body or filled-in subject, turns click tracking off by default, and records only the site address when click tracking is on. With click tracking and the project's workflow link tagging on, a link to the sender's domain without a query can also get the workflow run tag, so its clicks can count as sessions. PostHog adds no run tag to a link with a query. Can change at any time. */
    sensitive?: boolean
    /**
     * Whether links in emails sent from this template are rewritten to count clicks. Null uses the default: off when `sensitive` is true, on when `sensitive` is false. Set true to opt a sensitive template into click tracking, or false to turn click tracking off. Changing `sensitive` resets this to null unless `click_tracking_enabled` is sent in the same request.
     * @nullable
     */
    click_tracking_enabled?: boolean | null
    /**
     * The workflow that sends this template over the transactional email or push API. Null until the template is made transactional. Each content save writes a new version of it.
     * @nullable
     */
    readonly transactional_hog_flow_id?: string | null
    /** Unpublished edits to a transactional template's content. Sends keep using `content`. Saving `content` publishes it and clears the draft. Set null to discard the draft. */
    draft_content?: MessageTemplateContentApi | null
    /** Whether the template has unpublished edits in `draft_content`. */
    readonly has_draft?: boolean
}

/**
 * * `update_content` - update_content
 * * `update_column` - update_column
 * * `update_row` - update_row
 * * `update_body` - update_body
 * * `add_content` - add_content
 * * `remove_content` - remove_content
 * * `move_content` - move_content
 * * `add_row` - add_row
 * * `remove_row` - remove_row
 */
export type EmailTemplateDesignOperationEnumApi =
    (typeof EmailTemplateDesignOperationEnumApi)[keyof typeof EmailTemplateDesignOperationEnumApi]

export const EmailTemplateDesignOperationEnumApi = {
    UpdateContent: 'update_content',
    UpdateColumn: 'update_column',
    UpdateRow: 'update_row',
    UpdateBody: 'update_body',
    AddContent: 'add_content',
    RemoveContent: 'remove_content',
    MoveContent: 'move_content',
    AddRow: 'add_row',
    RemoveRow: 'remove_row',
} as const

export interface DesignOperationApi {
    /** Design edit. update_content {id, patch}: deep-merge patch into the content block's fields (a null leaf deletes that key) — the surgical path, e.g. change just values.text. update_row / update_column {id, patch} and update_body {patch}: same deep-merge for row/column/body-level settings. add_content {column_id, content, index?}: insert a content block into a column (id and Unlayer numbering are filled in for you). remove_content {id} / move_content {id, column_id, index?}: delete or relocate a block. add_row {row, index?} / remove_row {id}: add or delete a row.
     *
     * * `update_content` - update_content
     * * `update_column` - update_column
     * * `update_row` - update_row
     * * `update_body` - update_body
     * * `add_content` - add_content
     * * `remove_content` - remove_content
     * * `move_content` - move_content
     * * `add_row` - add_row
     * * `remove_row` - remove_row */
    op: EmailTemplateDesignOperationEnumApi
    /** Target node id. Required for update_content/column/row, remove_content, remove_row, move_content. */
    id?: string
    /** Target column id. Required for add_content and move_content. */
    column_id?: string
    /** update_* only. Partial fields deep-merged into the existing node; a null leaf deletes that key. e.g. {values: {text: '<p>Hi</p>'}} changes only the block's text. */
    patch?: unknown
    /** add_content only. A content block {type, values: {...}}; omit id and values._meta — they're assigned server-side. type is one of text, heading, button, image, divider, html, etc. */
    content?: unknown
    /** add_row only. A full row {cells, columns: [{contents: [...], values}], values}; ids and Unlayer numbering are assigned server-side for the row and everything nested in it. */
    row?: unknown
    /** add_*\/move_content only. 0-based insert position; omit to append to the end. */
    index?: number
}

export interface PatchedDesignPatchApi {
    /** Ordered edits applied atomically to a template's Unlayer design: the stored design is read, the ops are applied in order, the result is validated and re-rendered to HTML, and it's saved only if valid — otherwise the template is unchanged. Reference blocks by id so you never resend the whole design. */
    operations?: DesignOperationApi[]
}

/**
 * * `email` - email
 * * `push` - push
 */
export type ExpectedTypeEnumApi = (typeof ExpectedTypeEnumApi)[keyof typeof ExpectedTypeEnumApi]

export const ExpectedTypeEnumApi = {
    Email: 'email',
    Push: 'push',
} as const

export interface MakeTransactionalApi {
    /**
     * ID of the verified email sender integration the email is sent from. Defaults to the project's default sender. Ignored for push templates.
     * @nullable
     */
    from_integration_id?: number | null
    /** The template type the caller means to make transactional. A template of another type is refused, so a push tool can't make an email template transactional, and the other way round.
     *
     * * `email` - email
     * * `push` - push */
    expected_type?: ExpectedTypeEnumApi
    /**
     * Digest of the push template that a person confirmed. The template is refused with the code `template_changed` when it has changed since, and nothing happens. Only for push templates.
     * @maxLength 64
     */
    confirmed_digest?: string
}

/**
 * Data for the template's Liquid placeholders, available as `variables`. For example `{"reset_link": "https://..."}` fills `{{ variables.reset_link }}`.
 */
export type SendTransactionalEmailApiMessageData = { [key: string]: unknown }

export interface TransactionalEmailIdentifiersApi {
    /**
     * Distinct ID the email's engagement events (sent, delivered, opened, clicked, bounced) are captured under. Defaults to the recipient's email address. The events join the person who has this ID, or start a new person when nobody has it. No events are captured when the project's engagement events setting is off, or when `tracking` or `capture_engagement` turns engagement off for a send with `template_key`. The template can't read the person's properties, so pass everything it needs in `message_data`.
     * @maxLength 400
     * @nullable
     */
    distinct_id?: string | null
}

export interface SendTransactionalEmailApi {
    /** Email address of the recipient. */
    to: string
    /** Data for the template's Liquid placeholders, available as `variables`. For example `{"reset_link": "https://..."}` fills `{{ variables.reset_link }}`. */
    message_data?: SendTransactionalEmailApiMessageData
    /** Who the email is for, used to attribute engagement events. */
    identifiers?: TransactionalEmailIdentifiersApi
}

/**
 * * `manual` - Manual
 * * `detected` - Detected from GitHub
 */
export type CodeEmailSourceOriginEnumApi =
    (typeof CodeEmailSourceOriginEnumApi)[keyof typeof CodeEmailSourceOriginEnumApi]

export const CodeEmailSourceOriginEnumApi = {
    Manual: 'manual',
    Detected: 'detected',
} as const

export interface CodeEmailApi {
    /** The code email's ID. */
    id: string
    /** The `template_key` your code sends under. Each key is one email. */
    key: string
    /** The hidden workflow that sends this key's emails. */
    hog_flow_id: string
    /** What the email is for. Empty when nobody added one. */
    description: string
    /** Tags for organizing transactional emails. */
    tags: string[]
    /** True when PostHog keeps no copy of each sent email's body, turns click tracking off by default, and records only the site address of a clicked link when click tracking is on. */
    sensitive: boolean
    /**
     * A link to the file in your repository that sends this email. Null when unlinked.
     * @nullable
     */
    source_url: string | null
    /** How `source_url` was set: `manual` when a person linked or unlinked it, `detected` when PostHog found the file in a connected GitHub repository. Setting `source_url` makes it `manual`. Null when no link was ever set or cleared.
     *
     * * `manual` - Manual
     * * `detected` - Detected from GitHub */
    readonly source_origin: CodeEmailSourceOriginEnumApi | null
    /** When your code first sent under this key. */
    created_at: string
    /**
     * Your access level to this email's workflow, such as `viewer` or `editor`. Editing the description, the tags or the source file needs `editor`.
     * @nullable
     */
    user_access_level: string | null
}

export interface PatchedCodeEmailUpdateApi {
    /**
     * What the email is for.
     * @maxLength 1000
     */
    description?: string
    /**
     * Tags for organizing transactional emails. Replaces the current tags. Send an empty list to remove them all.
     * @maxItems 10
     * @items.maxLength 255
     */
    tags?: string[]
    /** A link to the file in your repository that sends this email, such as a GitHub or GitLab file link. Must start with http:// or https://. Send null or an empty string to unlink it. */
    source_url?: string | null
}

export interface CodeEmailSourceCandidateApi {
    /** The repository that holds the file, as `owner/name`. */
    repository: string
    /** The file's path in the repository. */
    path: string
    /** The line that holds the key: the first one next to an email send call, otherwise the first match. */
    line: number
    /** A link to that line on the repository's default branch. Send it as `source_url` to link the file. */
    url: string
    /** True when the key is within five lines of an email send call, so the file most likely sends it. */
    call_site: boolean
}

export interface CodeEmailSourceCandidatesApi {
    /** One entry per file in the project's connected GitHub repositories that holds the key exactly, files with a send call first. Test, fixture and build files are left out. Empty when nothing matched or the project has no GitHub integration. */
    candidates: CodeEmailSourceCandidateApi[]
    /** False when part of the search did not finish, such as a repository GitHub could not search or a file it could not read, so a file may be missing from `candidates`. */
    complete: boolean
}

/**
 * * `queued` - Queued
 * * `failed` - Failed
 * * `sent` - Sent
 * * `delivered` - Delivered
 * * `bounced` - Bounced
 * * `complained` - Complained
 */
export type EmailDeliveryStatusEnumApi = (typeof EmailDeliveryStatusEnumApi)[keyof typeof EmailDeliveryStatusEnumApi]

export const EmailDeliveryStatusEnumApi = {
    Queued: 'queued',
    Failed: 'failed',
    Sent: 'sent',
    Delivered: 'delivered',
    Bounced: 'bounced',
    Complained: 'complained',
} as const

export interface TransactionalEmailLogEntryApi {
    /** The `message_id` that the send returned. */
    message_id: string
    /** When the send was queued. */
    created_at: string
    /** The email's delivery status. `queued` waits to go out, `sent` reached the email provider, `delivered` was accepted by the recipient's mail server, `bounced` and `complained` came back later, and `failed` was not sent.
     *
     * * `queued` - Queued
     * * `failed` - Failed
     * * `sent` - Sent
     * * `delivered` - Delivered
     * * `bounced` - Bounced
     * * `complained` - Complained */
    status: EmailDeliveryStatusEnumApi
    /** When the email reached its delivery status. */
    status_at: string
    /**
     * Why a failed email was not sent, or the bounce type. Null otherwise.
     * @nullable
     */
    reason: string | null
    /** The address the email was sent to. */
    recipient: string
    /** The workflow behind the transactional email. */
    workflow_id: string
    /**
     * The transactional email template. Null when it no longer exists.
     * @nullable
     */
    template_id: string | null
    /** The template's name. Empty when it was deleted. */
    template_name: string
    /**
     * The email sent from code under a `template_key`, for a send that has no template. Null otherwise.
     * @nullable
     */
    code_email_id: string | null
    /** The domain the email was sent from. Empty before it was sent. */
    sending_domain: string
    /** Whether the recipient opened the email. */
    opened: boolean
    /** Whether the recipient clicked a link in the email. */
    clicked: boolean
}

export interface TransactionalEmailLogListApi {
    /** Sends, newest first. */
    results: TransactionalEmailLogEntryApi[]
    /** Whether another page follows. */
    has_more: boolean
}

/**
 * * `queued` - Queued
 * * `failed` - Failed
 * * `sent` - Sent
 * * `delivered` - Delivered
 * * `bounced` - Bounced
 * * `complained` - Complained
 * * `opened` - Opened
 * * `clicked` - Clicked
 */
export type EmailLogEventKindEnumApi = (typeof EmailLogEventKindEnumApi)[keyof typeof EmailLogEventKindEnumApi]

export const EmailLogEventKindEnumApi = {
    Queued: 'queued',
    Failed: 'failed',
    Sent: 'sent',
    Delivered: 'delivered',
    Bounced: 'bounced',
    Complained: 'complained',
    Opened: 'opened',
    Clicked: 'clicked',
} as const

export interface TransactionalEmailLogEventApi {
    /** What happened. The delivery statuses, plus `opened` and `clicked` for what the recipient did.
     *
     * * `queued` - Queued
     * * `failed` - Failed
     * * `sent` - Sent
     * * `delivered` - Delivered
     * * `bounced` - Bounced
     * * `complained` - Complained
     * * `opened` - Opened
     * * `clicked` - Clicked */
    kind: EmailLogEventKindEnumApi
    /** When it happened. */
    at: string
    /**
     * Why a send failed, or the bounce type. Null otherwise.
     * @nullable
     */
    reason: string | null
}

export interface TransactionalEmailTrackingApi {
    /** False when the email went out with open tracking off, so it can never record an open. */
    opens: boolean
    /** False when the email went out with click tracking off, so it can never record a click. */
    clicks: boolean
}

export interface TransactionalEmailLogDetailApi {
    /** The `message_id` that the send returned. */
    message_id: string
    /** When the send was queued. */
    created_at: string
    /** The email's delivery status. `queued` waits to go out, `sent` reached the email provider, `delivered` was accepted by the recipient's mail server, `bounced` and `complained` came back later, and `failed` was not sent.
     *
     * * `queued` - Queued
     * * `failed` - Failed
     * * `sent` - Sent
     * * `delivered` - Delivered
     * * `bounced` - Bounced
     * * `complained` - Complained */
    status: EmailDeliveryStatusEnumApi
    /** When the email reached its delivery status. */
    status_at: string
    /**
     * Why a failed email was not sent, or the bounce type. Null otherwise.
     * @nullable
     */
    reason: string | null
    /** The address the email was sent to. */
    recipient: string
    /** The workflow behind the transactional email. */
    workflow_id: string
    /**
     * The transactional email template. Null when it no longer exists.
     * @nullable
     */
    template_id: string | null
    /** The template's name. Empty when it was deleted. */
    template_name: string
    /**
     * The email sent from code under a `template_key`, for a send that has no template. Null otherwise.
     * @nullable
     */
    code_email_id: string | null
    /** The domain the email was sent from. Empty before it was sent. */
    sending_domain: string
    /** Whether the recipient opened the email. */
    opened: boolean
    /** Whether the recipient clicked a link in the email. */
    clicked: boolean
    /** Everything that happened, oldest first. */
    timeline: TransactionalEmailLogEventApi[]
    /** The subject the email went out with. Empty when it was never sent. */
    subject: string
    /** The distinct ID the send named. Empty when it named none. */
    distinct_id: string
    /** The workflow step that sent the email, which the rendered email is stored under. Empty when no rendered email was stored. */
    action_id: string
    /** True when the template is marked sensitive, so no rendered body or subject values are kept. */
    sensitive: boolean
    /** What PostHog tracked for this email, in the terms of the send request's `tracking` option. Each kind reads true until the email's sent status arrives, and for an email sent before PostHog recorded it. */
    tracking: TransactionalEmailTrackingApi
}

export interface TransactionalEmailActivityEventApi {
    /** The event's UUID. */
    uuid: string
    /** The event name, such as `$pageview` or a custom event. */
    event: string
    /** When the event happened. */
    timestamp: string
    /**
     * The page the person was on. Null when not set.
     * @nullable
     */
    current_url: string | null
    /**
     * The path of that page, such as `/pricing`.
     * @nullable
     */
    pathname: string | null
    /**
     * The session the event belongs to. Use it to find the session recording. Null for events captured without a session, such as server-side events.
     * @nullable
     */
    session_id: string | null
    /**
     * What an autocaptured event did, such as `click` or `submit`. Null otherwise.
     * @nullable
     */
    event_type: string | null
    /** The element an autocaptured event happened on, with its parents. Empty for other events. */
    elements_chain: string
}

export interface TransactionalEmailActivitySessionApi {
    /** The session ID, the same one session recordings use. */
    session_id: string
    /** The first event of this session in the window. */
    first_event_at: string
    /** The last event of this session in the window. */
    last_event_at: string
    /** How many of the returned events belong to this session. */
    event_count: number
    /** True when none of the session's events came before the send, so the person started it after the email. */
    started_after_send: boolean
}

export interface TransactionalEmailClickApi {
    /** When the recipient clicked. */
    at: string
    /**
     * The link that was clicked, with no path for an email marked sensitive. Null when no engagement event of the click carries a link: the project or the send turned engagement events off, the send named no distinct ID, or the link could not be read.
     * @nullable
     */
    link_url: string | null
}

export interface TransactionalEmailSendActivityApi {
    /** The distinct ID the send named. Empty when it named none, and then there are no events. */
    distinct_id: string
    /** When the email went to the provider, or when it was queued if it was never sent. */
    sent_at: string
    /** The person's events in the week before the send, oldest first. */
    before: TransactionalEmailActivityEventApi[]
    /** The person's events in the week after the send, oldest first. */
    after: TransactionalEmailActivityEventApi[]
    /** True when older events in the window were left out. */
    has_more_before: boolean
    /** True when later events in the window were left out. */
    has_more_after: boolean
    /** The sessions the returned events belong to, in the order they first appear. */
    sessions: TransactionalEmailActivitySessionApi[]
    /** The newest 200 clicks on the email's links, oldest first. */
    clicks: TransactionalEmailClickApi[]
    /** True when older clicks were left out. */
    has_more_clicks: boolean
}

export interface TransactionalEmailConversionsApi {
    /** Sends in this group that named a person, newest 10,000 at most. */
    sends: number
    /** Of those, sends whose person did the event within window_days of the click, or of the send when nobody clicked. */
    converted: number
}

export interface TransactionalEmailImpactApi {
    /** Sends that left PostHog, including those that bounced. */
    sent: number
    /** Sends the recipient's mail server accepted. */
    delivered: number
    /** Sends opened at least once. */
    opened: number
    /** Sends with at least one tracked link click. */
    clicked: number
    /** Delivered sends nobody clicked, of those that tracked clicks. */
    not_clicked: number
    /** Sends that went out with open and click tracking off, counted by when they were queued like the other counts. They can't record an open or a click. */
    untracked: number
    /** Sends that went out with opens tracked and click tracking off, counted like `untracked`. They can't record a click, so `not_clicked` and `without_click` leave them out, along with the `untracked` sends. */
    clicks_untracked: number
    /** How many days after the click or the send the event counts. */
    window_days: number
    /** Clicked sends and how many converted. Null without an event. */
    after_click: TransactionalEmailConversionsApi | null
    /** Delivered sends nobody clicked and how many converted. Null without an event. */
    without_click: TransactionalEmailConversionsApi | null
    /**
     * Sessions with a pageview from a link in this email: the pageview URL carries the ph_workflow_run tag of one of its clicked sends, up to window_days after the period. Reads the newest 10,000 clicked sends at most, see sessions_capped_at. Sends that went out while link tagging was off carry no tag. Null when link_tagging_enabled is false, when the user has no access to querying events, or when the count could not be computed.
     * @nullable
     */
    sessions: number | null
    /**
     * Set when the period has more clicked sends than sessions reads: sessions then counts only the newest this many clicked sends. Null when sessions covers every clicked send, or when sessions is null.
     * @nullable
     */
    sessions_capped_at: number | null
    /** Whether the project setting that tags tracked links on the sender's own domain with ph_workflow_run is on now. The tag connects a click to its session. When false, sessions is null. Set it with workflows_config.email_workflow_run_link_tag_enabled in the project settings. */
    link_tagging_enabled: boolean
}

export interface TransactionalEmailImpactSessionApi {
    /** The session ID, the same one session recordings use. */
    session_id: string
    /** The send in the ph_workflow_run tag of the session's earliest pageview from the sends read. */
    message_id: string
    /** The session's earliest pageview from a link in the sends read. */
    first_pageview_at: string
}

export interface TransactionalEmailImpactSessionsApi {
    /** Sessions with a pageview whose URL carries the ph_workflow_run tag of a clicked send read, up to 7 days after the period, newest first pageview first, 200 at most. Empty while link tagging is off, when `impact` returns no session count. */
    sessions: TransactionalEmailImpactSessionApi[]
    /** True when sessions may be left out: there are more than 200, or only the newest clicked sends were read, because they reach 10,000 or more than one query holds. */
    has_more: boolean
}

export interface TransactionalEmailResultsApi {
    /** People the email was sent to in the date range. */
    recipients: number
    /** Of those, people who did the event within the window. */
    converted: number
    /** The sum of the revenue property on those events. */
    revenue: number
    /**
     * Median hours from the first send to the first conversion. Null when none converted.
     * @nullable
     */
    median_hours_to_convert: number | null
}

export interface TransactionalEmailStatsRowApi {
    /** The template ID or the sending domain. */
    key: string
    /** The template name or the sending domain. Empty for a deleted template. */
    label: string
    /**
     * The template that sent this row's emails. Null for a deleted template, emails sent from code, and a sending domain.
     * @nullable
     */
    template_id: string | null
    /**
     * The email sent from code under a `template_key`, for a row of sends that have no template. Null otherwise.
     * @nullable
     */
    code_email_id: string | null
    /** Emails that reached the email provider. */
    sent: number
    /** Emails the recipient's mail server accepted. */
    delivered: number
    /** Emails that bounced. */
    bounced: number
    /** Emails the recipient marked as spam. */
    complained: number
    /** Emails the recipient opened. */
    opened: number
    /** Emails where the recipient clicked a link. */
    clicked: number
    /** Emails that were not sent. */
    failed: number
}

export interface TransactionalEmailStatsApi {
    /** One row per group, busiest first. */
    results: TransactionalEmailStatsRowApi[]
}

/**
 * * `minute` - Minute
 * * `hour` - Hour
 * * `day` - Day
 */
export type EmailStatsIntervalEnumApi = (typeof EmailStatsIntervalEnumApi)[keyof typeof EmailStatsIntervalEnumApi]

export const EmailStatsIntervalEnumApi = {
    Minute: 'minute',
    Hour: 'hour',
    Day: 'day',
} as const

export interface TransactionalEmailStatsCountsApi {
    /** Emails that reached the email provider. */
    sent: number
    /** Emails the recipient's mail server accepted. */
    delivered: number
    /** Emails that bounced. */
    bounced: number
    /** Emails the recipient marked as spam. */
    complained: number
    /** Emails that were not sent. */
    failed: number
}

export interface TransactionalEmailStatsBucketApi {
    /** When this time bucket starts. */
    start: string
    /** Sends queued during this bucket. */
    counts: TransactionalEmailStatsCountsApi
}

export interface TransactionalEmailStatsOverTimeApi {
    /** The width of each bucket. A `minute` bucket spans five minutes.
     *
     * * `minute` - Minute
     * * `hour` - Hour
     * * `day` - Day */
    interval: EmailStatsIntervalEnumApi
    /** The project timezone that the buckets start in. */
    timezone: string
    /** Every bucket in the period, oldest first. */
    buckets: TransactionalEmailStatsBucketApi[]
    /** Totals for the same length of time just before the period. Null when retention no longer covers it. */
    previous: TransactionalEmailStatsCountsApi | null
}

export interface TransactionalPushLogEntryApi {
    /** The ID of this send. */
    run_id: string
    /** When the send was queued. */
    created_at: string
    /** What happened. `sending` is still running, `sent` reached at least one of the person's devices, `not_sent` reached none, for example because the person has no device or its token expired, and `failed` stopped with an error.
     *
     * * `sending` - Sending
     * * `sent` - Sent
     * * `not_sent` - Not sent
     * * `failed` - Failed */
    status: PushSendStatusEnumApi
    /** The warnings and errors the send logged, oldest first. They say why a push was not sent. */
    messages: string[]
    /** The distinct ID the push was sent to. */
    distinct_id: string
    /** The person behind the distinct ID. Empty when none was found. */
    person_id: string
    /** The workflow behind the push notification. */
    workflow_id: string
    /**
     * The push notification that was sent.
     * @nullable
     */
    template_id: string | null
    /** The push notification's name. */
    template_name: string
    /** The title the push went out with. Empty when it was not sent. */
    title: string
}

export interface TransactionalPushLogListApi {
    /** Sends, newest first. */
    results: TransactionalPushLogEntryApi[]
    /** Whether another page follows. */
    has_more: boolean
}

export interface TransactionalPushStatsRowApi {
    /** The push notification. */
    template_id: string
    /** The push notification's name. */
    template_name: string
    /** Sends that reached at least one device. */
    sent: number
    /** Sends that reached no device. */
    not_sent: number
    /** Sends that stopped with an error. */
    failed: number
}

export interface TransactionalPushStatsApi {
    /** One row per push notification, busiest first. */
    results: TransactionalPushStatsRowApi[]
}

export interface WorkflowEmailSendApi {
    /** The workflow run that sent the email. */
    invocation_id: string
    /** The email step that sent it. A run can send one email per step. */
    action_id: string
    /** The workflow or broadcast that sent the email. */
    workflow_id: string
    /** The distinct ID of the person the email went to. Empty when no engagement event names it. */
    distinct_id: string
    /** The address the email was sent to. */
    recipient: string
    /** The subject the email went out with. Empty for a sensitive template or when no engagement event names it. */
    subject: string
    /** When the email went to the provider. */
    sent_at: string
    /** The email's delivery status. `sent` reached the email provider, `delivered` was accepted by the recipient's mail server, and `bounced` came back later.
     *
     * * `queued` - Queued
     * * `failed` - Failed
     * * `sent` - Sent
     * * `delivered` - Delivered
     * * `bounced` - Bounced
     * * `complained` - Complained */
    status: EmailDeliveryStatusEnumApi
    /** Whether the recipient opened the email in the week after the send. */
    opened: boolean
    /** Whether the recipient clicked a link in the email in the week after the send. */
    clicked: boolean
}

export interface WorkflowEmailListApi {
    /** Sends, newest first. */
    results: WorkflowEmailSendApi[]
    /** Whether another page follows. */
    has_more: boolean
    /** Whether the project records engagement events now. Sends made while it was off show no subject, delivery, opens or clicks. */
    engagement_events_enabled: boolean
}

export interface WorkflowEmailDetailApi {
    /** The workflow run that sent the email. */
    invocation_id: string
    /** The email step that sent it. A run can send one email per step. */
    action_id: string
    /** The workflow or broadcast that sent the email. */
    workflow_id: string
    /** The distinct ID of the person the email went to. Empty when no engagement event names it. */
    distinct_id: string
    /** The address the email was sent to. */
    recipient: string
    /** The subject the email went out with. Empty for a sensitive template or when no engagement event names it. */
    subject: string
    /** When the email went to the provider. */
    sent_at: string
    /** The email's delivery status. `sent` reached the email provider, `delivered` was accepted by the recipient's mail server, and `bounced` came back later.
     *
     * * `queued` - Queued
     * * `failed` - Failed
     * * `sent` - Sent
     * * `delivered` - Delivered
     * * `bounced` - Bounced
     * * `complained` - Complained */
    status: EmailDeliveryStatusEnumApi
    /** Whether the recipient opened the email in the week after the send. */
    opened: boolean
    /** Whether the recipient clicked a link in the email in the week after the send. */
    clicked: boolean
    /** The send, then deliveries, bounces, opens and clicks in the 7 days after it, oldest first. */
    timeline: TransactionalEmailLogEventApi[]
}

export interface TransactionalEmailActivityApi {
    /** The distinct ID the send named. Empty when it named none, and then there are no events. */
    distinct_id: string
    /** When the email went to the provider, or when it was queued if it was never sent. */
    sent_at: string
    /** The person's events in the week before the send, oldest first. */
    before: TransactionalEmailActivityEventApi[]
    /** The person's events in the week after the send, oldest first. */
    after: TransactionalEmailActivityEventApi[]
    /** True when older events in the window were left out. */
    has_more_before: boolean
    /** True when later events in the window were left out. */
    has_more_after: boolean
    /** The sessions the returned events belong to, in the order they first appear. */
    sessions: TransactionalEmailActivitySessionApi[]
}

export type MessagingEmailsStatusRetrieveParams = {
    /**
     * The `idempotency_key` the send was made with, when you don't have its `message_id`, for example after a lost response.
     * @minLength 1
     */
    idempotency_key?: string
    /**
     * The `message_id` that the send returned.
     */
    message_id?: string
}

export type MessagingPushesStatusRetrieveParams = {
    /**
     * The `Idempotency-Key` the send was made with, when you don't have its `message_id`, for example after a lost response. Name the push template in `template_id` too.
     * @minLength 1
     */
    idempotency_key?: string
    /**
     * The `message_id` that the send returned.
     */
    message_id?: string
    /**
     * The push template the send named, with `idempotency_key`. A key names a send of one template only.
     */
    template_id?: string
}

export type MessagingCategoriesListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type MessagingPreferencesExportOptOutsCsvRetrieveParams = {
    /**
     * Message category key to export. If omitted, exports recipients opted out of all marketing messages.
     */
    category_key?: string
}

export type MessagingPreferencesOptOutsRetrieveParams = {
    /**
     * Message category key to list opt-outs for. If omitted, lists recipients opted out of all marketing messages.
     */
    category_key?: string
    page?: number
    page_size?: number
    /**
     * Case-insensitive substring match on the recipient identifier.
     * @maxLength 512
     */
    search?: string
}

export type MessagingSuppressionsSuppressionsRetrieveParams = {
    page?: number
    page_size?: number
    /**
     * Case-insensitive substring match on the recipient email address.
     * @maxLength 512
     */
    search?: string
}

export type MessagingTemplatesListParams = {
    /**
     * With true, leave out `content` and `draft_content` from each template, for lists that show names and metadata only. `has_draft` still says whether a draft exists.
     */
    basic?: boolean
    /**
     * List only templates created by the user with this ID.
     */
    created_by?: number
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * List only templates whose name, description or a tag contains this text, ignoring case.
     * @maxLength 400
     */
    search?: string
    /**
     * List only templates that carry at least one of these tags. Repeat the parameter for each tag.
     * @maxItems 500
     * @items.maxLength 255
     */
    tags?: string[]
    /**
     * With true, list only templates sent over the transactional email API. With false, only the others. Leave out to list all templates.
     * @nullable
     */
    transactional?: boolean | null
    /**
     * List only templates of this type. Leave out to list every type.
     *
     * * `email` - Email
     * * `push` - Push
     * @nullable
     */
    type?: MessagingTemplatesListType
}

export type MessagingTemplatesListType =
    | (typeof MessagingTemplatesListType)[keyof typeof MessagingTemplatesListType]
    | null

export const MessagingTemplatesListType = {
    Email: 'email',
    Push: 'push',
} as const

export type TransactionalEmailLogListParams = {
    /**
     * Only sends queued at or after this time. Defaults to 7 days ago. The log keeps sends for 30 days.
     */
    date_from?: string
    /**
     * Only sends queued before this time. Defaults to now.
     */
    date_to?: string
    /**
     * Page size.
     * @minimum 1
     * @maximum 200
     */
    limit?: number
    /**
     * Sends to skip.
     * @minimum 0
     */
    offset?: number
    /**
     * Only sends whose delivery status has this reason, such as `soft` for a soft bounce or `sending_paused` for a send skipped while sending was paused.
     * @minLength 1
     * @maxLength 64
     */
    reason?: string
    /**
     * A `message_id` for an exact match, or part of the recipient's email address.
     */
    search?: string
    /**
     * Only sends in this delivery status.
     *
     * * `queued` - Queued
     * * `failed` - Failed
     * * `sent` - Sent
     * * `delivered` - Delivered
     * * `bounced` - Bounced
     * * `complained` - Complained
     * @minLength 1
     */
    status?: TransactionalEmailLogListStatus
    /**
     * Only sends of the transactional email backed by this workflow.
     */
    workflow_id?: string
}

export type TransactionalEmailLogListStatus =
    (typeof TransactionalEmailLogListStatus)[keyof typeof TransactionalEmailLogListStatus]

export const TransactionalEmailLogListStatus = {
    Queued: 'queued',
    Failed: 'failed',
    Sent: 'sent',
    Delivered: 'delivered',
    Bounced: 'bounced',
    Complained: 'complained',
} as const

export type TransactionalEmailLogImpactRetrieveParams = {
    /**
     * Only sends queued at or after this time. Defaults to 7 days ago. The log keeps sends for 30 days.
     */
    date_from?: string
    /**
     * Only sends queued before this time. Defaults to now.
     */
    date_to?: string
    /**
     * The event that counts as a conversion, such as `signed_up`. Leave it out for the funnel alone.
     */
    event?: string
    /**
     * The workflow behind the transactional email.
     */
    workflow_id: string
}

export type TransactionalEmailLogImpactSessionsRetrieveParams = {
    /**
     * Only sends queued at or after this time. Defaults to 7 days ago. The log keeps sends for 30 days.
     */
    date_from?: string
    /**
     * Only sends queued before this time. Defaults to now.
     */
    date_to?: string
    /**
     * Only sessions whose first pageview from a link in the sends read came before this time. Applied before the 200-session limit.
     */
    landed_before?: string
    /**
     * The workflow behind the transactional email.
     */
    workflow_id: string
}

export type TransactionalEmailLogResultsRetrieveParams = {
    /**
     * Only sends queued at or after this time. Defaults to 7 days ago. The log keeps sends for 30 days.
     */
    date_from?: string
    /**
     * Only sends queued before this time. Defaults to now.
     */
    date_to?: string
    /**
     * The event that counts as a conversion, such as `signed_up`.
     * @minLength 1
     */
    event: string
    /**
     * An event property holding a revenue amount to add up.
     */
    revenue_property?: string
    /**
     * How many days after the first send the event still counts.
     * @minimum 1
     * @maximum 30
     */
    window_days?: number
    /**
     * The workflow behind the transactional email.
     */
    workflow_id: string
}

export type TransactionalEmailLogStatsRetrieveParams = {
    /**
     * Only sends queued at or after this time. Defaults to 7 days ago. The log keeps sends for 30 days.
     */
    date_from?: string
    /**
     * Only sends queued before this time. Defaults to now.
     */
    date_to?: string
    /**
     * Count per template or per sending domain.
     *
     * * `template` - Template
     * * `sending_domain` - Sending domain
     * @minLength 1
     */
    group_by?: TransactionalEmailLogStatsRetrieveGroupBy
}

export type TransactionalEmailLogStatsRetrieveGroupBy =
    (typeof TransactionalEmailLogStatsRetrieveGroupBy)[keyof typeof TransactionalEmailLogStatsRetrieveGroupBy]

export const TransactionalEmailLogStatsRetrieveGroupBy = {
    Template: 'template',
    SendingDomain: 'sending_domain',
} as const

export type TransactionalEmailLogStatsOverTimeRetrieveParams = {
    /**
     * Only sends queued at or after this time. Defaults to 7 days ago. The log keeps sends for 30 days.
     */
    date_from?: string
    /**
     * Only sends queued before this time. Defaults to now.
     */
    date_to?: string
}

export type TransactionalPushLogListParams = {
    /**
     * Only sends queued at or after this time. Defaults to 7 days ago. The log keeps sends for 30 days.
     */
    date_from?: string
    /**
     * Only sends queued before this time. Defaults to now.
     */
    date_to?: string
    /**
     * Page size.
     * @minimum 1
     * @maximum 200
     */
    limit?: number
    /**
     * Sends to skip.
     * @minimum 0
     */
    offset?: number
    /**
     * The recipient's exact distinct ID, or the ID of one send.
     */
    search?: string
    /**
     * Only sends with this outcome.
     *
     * * `sending` - Sending
     * * `sent` - Sent
     * * `not_sent` - Not sent
     * * `failed` - Failed
     * @minLength 1
     */
    status?: TransactionalPushLogListStatus
    /**
     * Only sends of the push notification backed by this workflow.
     */
    workflow_id?: string
}

export type TransactionalPushLogListStatus =
    (typeof TransactionalPushLogListStatus)[keyof typeof TransactionalPushLogListStatus]

export const TransactionalPushLogListStatus = {
    Sending: 'sending',
    Sent: 'sent',
    NotSent: 'not_sent',
    Failed: 'failed',
} as const

export type TransactionalPushLogStatsRetrieveParams = {
    /**
     * Only sends queued at or after this time. Defaults to 7 days ago. The log keeps sends for 30 days.
     */
    date_from?: string
    /**
     * Only sends queued before this time. Defaults to now.
     */
    date_to?: string
}

export type WorkflowEmailLogListParams = {
    /**
     * Only sends at or after this time. Defaults to 7 days ago.
     */
    date_from?: string
    /**
     * Only sends before this time. Defaults to now.
     */
    date_to?: string
    /**
     * Page size, at most 200.
     * @minimum 1
     * @maximum 200
     */
    limit?: number
    /**
     * Sends to skip.
     * @minimum 0
     */
    offset?: number
    /**
     * The workflow or broadcast whose sends to list.
     */
    workflow_id: string
}

export type WorkflowEmailLogRetrieveParams = {
    /**
     * The email step that sent the email, the `action_id` of a send.
     * @minLength 1
     * @maxLength 200
     */
    action_id: string
}

export type WorkflowEmailLogActivityRetrieveParams = {
    /**
     * The email step that sent the email, the `action_id` of a send.
     * @minLength 1
     * @maxLength 200
     */
    action_id: string
}
