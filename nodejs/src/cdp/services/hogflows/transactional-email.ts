import { Counter, Histogram } from 'prom-client'
import { z } from 'zod'

import {
    CyclotronInvocationQueueParametersEmailType,
    EmailAttachmentMetadata,
    MAX_EMAIL_ATTACHMENTS,
} from '~/cdp/schema/cyclotron'
import { SHA256_HEX } from '~/cdp/services/messaging/attachment-store'
import { SES_TAG_VALUE } from '~/cdp/services/messaging/helpers/transactional-email-identity'

export const MAX_COPY_RECIPIENTS = 10
export const ATTACHMENT_FILENAME_MAX_LENGTH = 255
export const ATTACHMENT_CONTENT_TYPE_MAX_LENGTH = 78
export const ATTACHMENT_CONTENT_ID_MAX_LENGTH = 78

export const RECIPIENT_ADDRESS_PATTERN =
    /^[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+)*@[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+$/

const CopyRecipientsSchema = z
    .array(z.string().email({ pattern: RECIPIENT_ADDRESS_PATTERN }))
    .max(MAX_COPY_RECIPIENTS)
    .readonly()
    .optional()

const MessageIdSchema = z
    .string()
    .max(255)
    .regex(/^<[!-;=?A-~]+@[!-;=?-~]+>$/)

export const SES_UNSUPPORTED_ATTACHMENT_EXTENSIONS: ReadonlySet<string> = new Set([
    '.ade',
    '.adp',
    '.app',
    '.asp',
    '.bas',
    '.bat',
    '.cer',
    '.chm',
    '.cmd',
    '.com',
    '.cpl',
    '.crt',
    '.csh',
    '.der',
    '.exe',
    '.fxp',
    '.gadget',
    '.hlp',
    '.hta',
    '.inf',
    '.ins',
    '.isp',
    '.its',
    '.js',
    '.jse',
    '.ksh',
    '.lib',
    '.lnk',
    '.mad',
    '.maf',
    '.mag',
    '.mam',
    '.maq',
    '.mar',
    '.mas',
    '.mat',
    '.mau',
    '.mav',
    '.maw',
    '.mda',
    '.mdb',
    '.mde',
    '.mdt',
    '.mdw',
    '.mdz',
    '.msc',
    '.msh',
    '.msh1',
    '.msh2',
    '.mshxml',
    '.msh1xml',
    '.msh2xml',
    '.msi',
    '.msp',
    '.mst',
    '.ops',
    '.pcd',
    '.pif',
    '.plg',
    '.prf',
    '.prg',
    '.reg',
    '.scf',
    '.scr',
    '.sct',
    '.shb',
    '.shs',
    '.sys',
    '.ps1',
    '.ps1xml',
    '.ps2',
    '.ps2xml',
    '.psc1',
    '.psc2',
    '.tmp',
    '.url',
    '.vb',
    '.vbe',
    '.vbs',
    '.vps',
    '.vsmacros',
    '.vss',
    '.vst',
    '.vsw',
    '.vxd',
    '.ws',
    '.wsc',
    '.wsf',
    '.wsh',
    '.xnk',
])

const lastExtension = (filename: string): string => {
    const dot = filename.lastIndexOf('.')
    return dot === -1 ? '' : filename.slice(dot).toLowerCase()
}

const CONTROL_CHARACTERS = /[\u0000-\u001f\u007f]/
const withoutControlCharacters = (field: string) =>
    [
        (value: string) => !CONTROL_CHARACTERS.test(value),
        { message: `${field} cannot contain control characters` },
    ] as const

const attachmentHeaderValue = (field: string, maxLength: number) => {
    const message = `${field} needs 1 to ${maxLength} characters`
    return z
        .string()
        .min(1, { message })
        .max(maxLength, { message })
        .refine(...withoutControlCharacters(field))
        .optional()
}

// SES sends at most 15 headers, and PostHog adds up to 7 of its own.
const MAX_CUSTOM_HEADERS = 8
const MAX_TAGS = 10
const LIST_HEADERS: ReadonlySet<string> = new Set([
    'in-reply-to',
    'references',
    'list-unsubscribe',
    'list-unsubscribe-post',
    'list-id',
])
// PostHog reads X-PostHog- and X-SES- headers to attribute delivery, so a caller can't set them. Django
// checks these rules, and refuses a name sent twice, in products/messaging/backend/presentation/views/code_send_fields.py.
// SES takes at most 870 characters per header value, and a non-ASCII value goes out RFC 2047 encoded at about
// three times its UTF-8 size.
const fitsAnSesHeader = (value: string): boolean =>
    /^[\x00-\x7f]*$/.test(value) ? value.length <= 870 : Buffer.byteLength(value) <= 200

const isCustomHeaderAllowed = (name: string): boolean => {
    const lowered = name.toLowerCase()
    return (
        /^[A-Za-z0-9][A-Za-z0-9-]{0,76}$/.test(name) &&
        !/^x-(posthog|ses)-/.test(lowered) &&
        (LIST_HEADERS.has(lowered) || lowered.startsWith('x-'))
    )
}

export const AcceptedSendSchema = z
    .object({
        content: z
            .object({
                subject: z.string().min(1),
                html: z.string().optional(),
                text: z.string().optional(),
            })
            .strict()
            .readonly()
            .refine((content) => !!content.html || !!content.text, { message: 'content needs html or text' })
            .optional(),
        from: z
            .object({
                integrationId: z.number().int(),
                email: z.string().optional(),
                name: z.string().optional(),
            })
            .strict()
            .readonly()
            .optional(),
        replyTo: z.array(z.string()).readonly().optional(),
        cc: CopyRecipientsSchema,
        bcc: CopyRecipientsSchema,
        sensitive: z.boolean().optional(),
        tracking: z
            .object({
                captureEngagement: z.boolean(),
                opens: z.literal(false).optional(),
                clicks: z.boolean().optional(),
            })
            .strict()
            .readonly()
            .refine((tracking) => !(tracking.opens === false && tracking.clicks === true), {
                message: 'click tracking needs open tracking',
            }),
        attachments: z
            .array(
                z
                    .object({
                        sha256: z.string().regex(SHA256_HEX),
                        filename: z
                            .string()
                            .min(1)
                            .max(ATTACHMENT_FILENAME_MAX_LENGTH, {
                                message: `filename can be at most ${ATTACHMENT_FILENAME_MAX_LENGTH} characters`,
                            })
                            .refine(...withoutControlCharacters('filename'))
                            .refine((filename) => !SES_UNSUPPORTED_ATTACHMENT_EXTENSIONS.has(lastExtension(filename)), {
                                error: (issue) => {
                                    const filename = String(issue.input)
                                    return `SES does not send ${lastExtension(filename)} files, so ${filename} cannot be attached`
                                },
                            }),
                        content_type: attachmentHeaderValue('content_type', ATTACHMENT_CONTENT_TYPE_MAX_LENGTH),
                        content_id: attachmentHeaderValue('content_id', ATTACHMENT_CONTENT_ID_MAX_LENGTH),
                    })
                    .strict()
                    .readonly()
            )
            .max(MAX_EMAIL_ATTACHMENTS)
            .readonly()
            .optional(),
        thread: z
            .object({ inReplyTo: MessageIdSchema, references: z.array(MessageIdSchema).max(100).readonly() })
            .strict()
            .readonly()
            .optional(),
        headers: z
            .record(
                z.string().refine(isCustomHeaderAllowed, { message: 'PostHog does not send this header' }),
                z
                    .string()
                    .min(1)
                    .refine(fitsAnSesHeader, { message: 'a header value is too long for SES once encoded' })
                    .refine(...withoutControlCharacters('a header value'))
            )
            .refine((headers) => Object.keys(headers).length <= MAX_CUSTOM_HEADERS, {
                message: `at most ${MAX_CUSTOM_HEADERS} headers`,
            })
            .refine(
                (headers) =>
                    Object.entries(headers).every(
                        ([name, value]) => /^[\x00-\x7f]*$/.test(value) || name.toLowerCase().startsWith('x-')
                    ),
                { message: 'only an X- header takes non-ASCII text' }
            )
            .readonly()
            .optional(),
        tags: z
            .record(z.string().regex(/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/), z.string().regex(SES_TAG_VALUE))
            .refine((tags) => Object.keys(tags).length <= MAX_TAGS, { message: `at most ${MAX_TAGS} tags` })
            .readonly()
            .optional(),
        category: z
            .object({
                id: z.string().min(1),
                type: z.enum(['marketing', 'transactional']),
                archived: z.literal(true).optional(),
            })
            .strict()
            .readonly()
            .optional(),
    })
    .strict()
    .readonly()
    .refine((send) => send.category?.type !== 'marketing' || !(send.cc?.length || send.bcc?.length), {
        message: 'a marketing send cannot copy recipients with cc or bcc',
        path: ['category'],
    })

export const BatchSendSchema = AcceptedSendSchema.unwrap()
    .omit({ cc: true, bcc: true, attachments: true, thread: true })
    .strict()
    .readonly()

export type AcceptedSend = z.infer<typeof AcceptedSendSchema>

export type QueuedSend = Omit<AcceptedSend, 'attachments'> & { attachments?: readonly EmailAttachmentMetadata[] }

export const acceptedSendEmailFields = (
    send: QueuedSend | undefined
): Partial<CyclotronInvocationQueueParametersEmailType> => ({
    ...(send?.content && {
        subject: send.content.subject,
        html: send.content.html ?? '',
        text: send.content.text ?? '',
        preheader: '',
    }),
    ...(send?.from && { from: { ...send.from } }),
    ...(send?.replyTo && { replyTo: send.replyTo.join(', ') }),
    ...(send?.cc && { cc: send.cc.join(', ') }),
    ...(send?.bcc && { bcc: send.bcc.join(', ') }),
    ...(send?.attachments && { attachments: send.attachments.map((file) => ({ ...file })) }),
    ...(send?.thread && { thread: { inReplyTo: send.thread.inReplyTo, references: [...send.thread.references] } }),
    ...(send?.headers && { headers: { ...send.headers } }),
    ...(send?.tags && { tags: { ...send.tags } }),
})

export const withSendCategory = <Step extends { type: string; config: object }>(
    step: Step,
    send: Pick<AcceptedSend, 'category'> | undefined
): Step => {
    if (!send?.category || step.type !== 'function_email') {
        return step
    }
    const { id, type } = send.category
    return {
        ...step,
        config: { ...step.config, message_category_id: id, message_category_type: type, skip_frequency_cap: true },
    }
}

const ScheduledAtSchema = z.string().datetime({ offset: true })

export const RescheduleRequestSchema = z.object({ scheduled_at: ScheduledAtSchema })

// What Django sends to run a transactional email's workflow once.
export const TransactionalEmailRequestSchema = z.object({
    to: z.string().email({ pattern: RECIPIENT_ADDRESS_PATTERN }),
    // The person the send is tracked against. Django falls back to the recipient's address.
    distinct_id: z.string().min(1),
    // The caller's `message_data`, available to the template as `variables`.
    variables: z.record(z.string(), z.any()).default({}),
    // The caller's `Idempotency-Key`. A repeat with the same key and request returns the first send.
    idempotency_key: z.string().min(1).max(255).optional(),
    scheduled_at: ScheduledAtSchema.optional(),
})

export const TEMPLATE_SEND_TOKEN_CLAIMS = { kind: undefined }
export const CODE_SEND_TOKEN_CLAIMS = { kind: 'code_send' }
export const ATTACHMENT_UPLOAD_TOKEN_CLAIMS = { kind: 'attachment_upload' }

export const AcceptedSendRequestSchema = TransactionalEmailRequestSchema.extend({ send: AcceptedSendSchema })

export type TransactionalEmailRequest = z.infer<typeof TransactionalEmailRequestSchema> & { send?: AcceptedSend }

export const transactionalEmailRecipients = ({ to, send }: TransactionalEmailRequest): string[] => [
    to,
    ...(send?.cc ?? []),
    ...(send?.bcc ?? []),
]

export const isRecipientFormatIssue = (issue: z.core.$ZodIssue): boolean =>
    issue.code === 'invalid_format' &&
    (issue.path[0] === 'to' || (issue.path[0] === 'send' && (issue.path[1] === 'cc' || issue.path[1] === 'bcc')))

export type TransactionalSendRefusal =
    | 'idempotency_key_reused'
    | 'intake_unavailable'
    | 'invalid_request'
    | 'not_sendable'
    | 'quota_limited'
    | 'sending_suspended'
    | 'sending_paused'
    | 'recipient_suppressed'
    | 'recipient_unreachable'
    | 'invalid_scheduled_at'
    | 'sandbox_recipient_not_member'
    | 'sandbox_fields_unsupported'
    | 'sandbox_sender_unavailable'

export type TransactionalEmailOutcome =
    | 'queued'
    | 'replayed'
    | TransactionalSendRefusal
    | 'not_configured'
    | 'unauthorized'
    | 'invalid_request'
    | 'not_found'
    | 'field_not_accepted'
    | 'workflow_can_wait'
    | 'workflow_shape_not_supported'
    | 'attachment_not_uploaded'
    | 'message_too_large'
    | 'category_not_found'
    | 'email_render_limit_exceeded'
    | 'utm_value_too_long'
    | 'email_body_too_many_tags'
    | 'delivery_unavailable'
    | 'error'

export const transactionalEmailRequestsTotal = new Counter({
    name: 'cdp_transactional_email_requests_total',
    help: 'Answers to Django for a transactional email, by outcome and route: `single` counts a request, `batch` counts each recipient of a batch. It records the answer, not the delivery: after `intake_unavailable` or `error`, the email may still go out.',
    labelNames: ['outcome', 'route'],
})

export const TRANSACTIONAL_EMAIL_STAGES = [
    'auth',
    'validate',
    'load',
    'build',
    'idempotency',
    'checks',
    'attachments',
    'queue_insert',
    'intake_produce',
    'metrics_flush',
] as const
export type TransactionalEmailStage = (typeof TRANSACTIONAL_EMAIL_STAGES)[number]

export const transactionalEmailStageDurationMs = new Histogram({
    name: 'cdp_transactional_email_stage_duration_ms',
    help: 'Milliseconds one transactional email request, or one batch (route `batch`), spends in each stage: auth (the JWT), validate (the body), load (the team and the workflow), build (the run and its idempotency fingerprint), idempotency (every Idempotency-Key call to Valkey), checks (suspension, pause, suppression, quota and MX), attachments (verifying the files and estimating the message, only for a send with files), queue_insert (the email queue insert), intake_produce (the produce to the intake topic and the wait for its ack, in intake async mode), metrics_flush (the hand-off of the result and status rows to the Kafka producer, without the wait for the broker), and total. A request records only the stages it reached, so a refusal shows in the stage that refused it.',
    labelNames: ['stage', 'route'],
    buckets: [1, 2.5, 5, 10, 25, 50, 100, 250, 500, 1_000, 2_500, 5_000, 10_000],
})

export type TransactionalEmailRoute = 'single' | 'batch'

// The stages of a request run back to back, so starting a stage ends the one before it. finish() records each stage
// once, with its summed time, so a stage entered twice (idempotency) still counts as one observation per request.
export class TransactionalEmailStageTimer {
    private readonly startedAt = performance.now()
    private current: { stage: TransactionalEmailStage; startedAt: number } | null = null
    private readonly durations = new Map<TransactionalEmailStage, number>()

    constructor(private readonly route: TransactionalEmailRoute = 'single') {}

    start(stage: TransactionalEmailStage): void {
        const now = performance.now()
        this.endCurrent(now)
        this.current = { stage, startedAt: now }
    }

    finish(): void {
        const now = performance.now()
        this.endCurrent(now)
        for (const [stage, durationMs] of this.durations) {
            transactionalEmailStageDurationMs.labels({ stage, route: this.route }).observe(durationMs)
        }
        transactionalEmailStageDurationMs.labels({ stage: 'total', route: this.route }).observe(now - this.startedAt)
    }

    private endCurrent(now: number): void {
        if (this.current) {
            const { stage, startedAt } = this.current
            this.durations.set(stage, (this.durations.get(stage) ?? 0) + now - startedAt)
            this.current = null
        }
    }
}
