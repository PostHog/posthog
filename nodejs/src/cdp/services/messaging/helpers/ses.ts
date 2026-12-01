import addressparser from 'nodemailer/lib/addressparser'
import { Counter } from 'prom-client'

import { MinimalAppMetric } from '~/cdp/types'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'

import { type EmailStatus, type EmailStatusReason } from '../email-status.service'
import { removeWorkflowRunTag } from './link-tags'
import { carriesPreferencesToken } from './preferences-token-link'
import { SesBounce, SesEventRecord, sanitizeSesField } from './ses-events'
import { SnsEnvelope, SnsEnvelopeVerifier } from './sns-envelope'
import { quoteMailbox, unquoteMailbox } from './suppressed-recipients'
import {
    EmailTrackingCodeSigner,
    MESSAGE_CREATED_HEADER_NAME,
    TRACKING_CODE_HEADER_NAME,
    trackingCodeFormatCounter,
} from './tracking-code'
import { sentTransactionalEmailIdentity } from './transactional-email-identity'

export const SES_NOTIFICATIONS_PER_BATCH = 200

const ADDRESS_DOES_NOT_EXIST_STATUS = /^5\.1\.(1|10)$/
const ADDRESS_DOES_NOT_EXIST_DIAGNOSTIC = /^(smtp;\s*)?5\d\d[\s-]+5\.1\.(1|10)(\s|$)/i

export function nonexistentRecipients(bounce: SesBounce): string[] {
    if (bounce.bounceType !== 'Permanent') {
        return []
    }
    return bounce.bouncedRecipients
        .filter(
            (r) =>
                bounce.bounceSubType === 'NoEmail' ||
                (bounce.bounceSubType === 'General' &&
                    (r.status
                        ? ADDRESS_DOES_NOT_EXIST_STATUS.test(r.status.trim())
                        : ADDRESS_DOES_NOT_EXIST_DIAGNOSTIC.test((r.diagnosticCode ?? '').trim())))
        )
        .map((r) => r.emailAddress)
}

const BOUNCE_TYPE_TO_METRIC_NAME: Record<'Permanent' | 'Transient' | 'Undetermined', MinimalAppMetric['metric_name']> =
    {
        Permanent: 'email_bounced_hard',
        Transient: 'email_bounced_transient',
        Undetermined: 'email_bounced_undetermined',
    }

export const BOUNCE_TYPE_TO_EVENT_PROPERTY: Record<
    'Permanent' | 'Transient' | 'Undetermined',
    'hard' | 'soft' | 'unknown'
> = {
    Permanent: 'hard',
    Transient: 'soft',
    Undetermined: 'unknown',
}

const EVENT_TYPE_TO_METRIC_NAME: Partial<Record<SesEventRecord['eventType'], MinimalAppMetric['metric_name']>> = {
    Open: 'email_opened',
    Click: 'email_link_clicked',
    Delivery: 'email_delivered',
    Bounce: 'email_bounced',
    Complaint: 'email_blocked',
    RenderingFailure: 'email_failed',
    Reject: 'email_failed',
}

export type SesEventLogLine = {
    level: 'warn' | 'error'
    message: string
}

const sesUnattributedEventsCounter = new Counter({
    name: 'email_tracking_unattributed_total',
    help: 'SES webhook records dropped because their tracking code was missing or unparseable',
    labelNames: ['event_type', 'reason'],
})

export const SES_LINK_INDEX_TAG = 'phl'

export const SES_SENSITIVE_TAG = 'ph_sensitive'

export const SES_EMAIL_STATUS_TAG = 'ph_email_status'

const isTransactionalMail = (mail: { tags?: Record<string, string[]> }): boolean =>
    mail.tags?.[SES_EMAIL_STATUS_TAG]?.[0] === 'true'

export type SesEmailStatusUpdate = {
    teamId: string
    invocationId: string
    status: EmailStatus
    reason?: EmailStatusReason
    timestamp: string
    messageCreatedAtMs?: number
}

const normalizeAddress = (address: string): string => unquoteMailbox(address).trim().toLowerCase()

const mailboxAddresses = (entries: string[]): Set<string> =>
    new Set(
        entries.flatMap((entry) =>
            addressparser(entry, { flatten: true })
                .map((parsed) => normalizeAddress(parsed.address))
                .filter((address) => address !== '')
        )
    )

const toHeaderAddresses = (rec: SesEventRecord): Set<string> => mailboxAddresses(rec.mail.commonHeaders?.to ?? [])

const reachesToRecipient = (to: Set<string>, addresses: string[]): boolean =>
    addresses.some((address) => to.has(normalizeAddress(address)))

const MAX_REPORTED_RECIPIENT_LENGTH = 512

const decodedMailbox = (address: string): string | null => {
    const decoded = unquoteMailbox(address)
    return decoded && decoded === decoded.trimStart() ? decoded : null
}

const singleMailbox = (entry: string): string | null => {
    const trimmed = entry.trimEnd()
    if (!trimmed.endsWith('>')) {
        return decodedMailbox(entry)
    }
    const parsed = addressparser(entry, { flatten: true })
    if (parsed.length !== 1) {
        return null
    }
    const { address } = parsed[0]
    if (!trimmed.endsWith(`<${address}>`) || quoteMailbox(unquoteMailbox(address)) !== address) {
        return null
    }
    return decodedMailbox(address)
}

const reportedMailbox = (entry: string): string | null =>
    entry.length > MAX_REPORTED_RECIPIENT_LENGTH ? null : singleMailbox(entry)

const singleMailboxes = (entries: string[]): Set<string> =>
    new Set(entries.flatMap((entry) => singleMailbox(entry)?.toLowerCase() ?? []))

const reportsToRecipient = (rec: SesEventRecord, entries: string[]): boolean => {
    const to = singleMailboxes(rec.mail.commonHeaders?.to ?? [])
    return entries.some((entry) => to.has(reportedMailbox(entry)?.toLowerCase() ?? ''))
}

const sesDeliveriesNotToRecipientCounter = new Counter({
    name: 'email_tracking_deliveries_not_to_recipient_total',
    help: 'SES Delivery records left out of email_delivered because they reached only cc or bcc recipients',
})

const countsAsDelivered = (rec: Extract<SesEventRecord, { eventType: 'Delivery' }>): boolean => {
    const to = toHeaderAddresses(rec)
    const recipients = rec.delivery.recipients ?? []
    if (to.size === 0 || recipients.length === 0 || reachesToRecipient(to, recipients)) {
        return true
    }
    sesDeliveriesNotToRecipientCounter.inc()
    return false
}

const sesRecipientsNotSentToCounter = new Counter({
    name: 'email_tracking_recipients_not_sent_to_total',
    help: 'Bounce and complaint recipients left out of suppression because the email was not sent to them',
    labelNames: ['event_type'],
})

export const sentToRecipients = <T extends { emailAddress: string }>(rec: SesEventRecord, recipients: T[]): T[] => {
    const sentTo = singleMailboxes(rec.mail.destination)
    const kept = recipients.flatMap((r) => {
        const address = reportedMailbox(r.emailAddress)
        return address !== null && sentTo.has(address.toLowerCase()) ? [{ ...r, emailAddress: address }] : []
    })
    if (kept.length < recipients.length) {
        sesRecipientsNotSentToCounter.inc({ event_type: rec.eventType }, recipients.length - kept.length)
    }
    return kept
}

const resolveEmailStatusUpdate = (
    rec: SesEventRecord
): Pick<SesEmailStatusUpdate, 'status' | 'reason' | 'timestamp'> | null => {
    switch (rec.eventType) {
        case 'Delivery':
            return reachesToRecipient(toHeaderAddresses(rec), rec.delivery.recipients ?? [])
                ? { status: 'delivered', timestamp: rec.delivery.timestamp }
                : null
        case 'Bounce':
            return reportsToRecipient(
                rec,
                rec.bounce.bouncedRecipients.map((r) => r.emailAddress)
            )
                ? {
                      status: 'bounced',
                      reason: BOUNCE_TYPE_TO_EVENT_PROPERTY[rec.bounce.bounceType],
                      timestamp: rec.bounce.timestamp,
                  }
                : null
        case 'Complaint':
            return rec.complaint.complaintFeedbackType?.toLowerCase() !== 'not-spam' &&
                reportsToRecipient(
                    rec,
                    rec.complaint.complainedRecipients.map((r) => r.emailAddress)
                )
                ? { status: 'complained', timestamp: rec.complaint.timestamp }
                : null
        case 'Reject':
            return { status: 'failed', reason: 'provider_rejected', timestamp: rec.mail.timestamp }
        case 'Open':
            return { status: 'opened', timestamp: rec.open.timestamp }
        case 'Click':
            return { status: 'clicked', timestamp: rec.click.timestamp }
        default:
            return null
    }
}

const sensitiveLinkOrigin = (link: string): string => {
    try {
        const url = new URL(link)
        return url.host ? `${url.protocol}//${url.host}` : url.protocol
    } catch {
        return ''
    }
}

const TRACKING_REDIRECT_PATH = '/public/m/redirect'

const unwrapTrackingRedirect = (link: string): string => {
    try {
        const url = new URL(link)
        if (!url.pathname.endsWith(TRACKING_REDIRECT_PATH)) {
            return link
        }
        return url.searchParams.get('target') || link
    } catch {
        return link
    }
}

export const resolveClickDestination = (link: string): string => removeWorkflowRunTag(unwrapTrackingRedirect(link))

const isSensitiveMail = (mail: { tags?: Record<string, unknown> } | undefined): boolean => {
    const values = mail?.tags?.[SES_SENSITIVE_TAG]
    return Array.isArray(values) && values[0] === 'true'
}

const sensitiveClickLink = (link: string): string => sensitiveLinkOrigin(resolveClickDestination(link))

type RecordedClickLink = { eventUrl: string; perLinkUrl: string }

const recordedClickLink = (isSensitive: boolean, link: string): RecordedClickLink => {
    if (isSensitive) {
        const origin = sensitiveClickLink(link)
        return { eventUrl: origin, perLinkUrl: origin }
    }
    const destination = resolveClickDestination(link)
    return {
        eventUrl: carriesPreferencesToken(link) ? sensitiveClickLink(link) : destination,
        perLinkUrl: normalizeClickUrl(destination),
    }
}

type LooseSesRecord = {
    mail?: { tags?: Record<string, unknown>; commonHeaders?: Record<string, unknown>; headers?: unknown }
    click?: { link?: unknown }
}

export const redactSensitiveNotification = (envelope: SnsEnvelope): SnsEnvelope => {
    let record: LooseSesRecord
    try {
        record = parseJSON(envelope.Message)
    } catch {
        return envelope
    }
    if (!record || typeof record !== 'object' || !isSensitiveMail(record.mail)) {
        return envelope
    }
    const { mail, click } = record
    const { subject: _subject, ...commonHeaders } = mail?.commonHeaders ?? {}
    const redacted: LooseSesRecord = {
        ...record,
        mail: {
            ...mail,
            ...(mail?.commonHeaders ? { commonHeaders } : {}),
            ...(Array.isArray(mail?.headers)
                ? {
                      headers: mail.headers.filter((header) => String(header?.name ?? '').toLowerCase() !== 'subject'),
                  }
                : {}),
        },
        ...(click && typeof click.link === 'string'
            ? { click: { ...click, link: sensitiveClickLink(click.link) } }
            : {}),
    }
    return { ...envelope, Message: JSON.stringify(redacted) }
}

const MAX_LINK_URL_LENGTH = 200

const UUID_SEGMENT = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const TOKEN_RUN_SEPARATORS = /[.\-_~]/
const HEX_RUN = /^[0-9a-f]{12,}$/i
const NUMERIC_RUN = /^[0-9]{6,}$/
const SINGLE_CASE_WORD = /^([a-z]+|[A-Z]+)$/
const MIN_RANDOM_RUN_LENGTH = 16
const OPAQUE_PATH_SEGMENT_PLACEHOLDER = '*'

const isOpaqueRun = (run: string): boolean =>
    HEX_RUN.test(run) || NUMERIC_RUN.test(run) || (run.length >= MIN_RANDOM_RUN_LENGTH && !SINGLE_CASE_WORD.test(run))

const isOpaquePathSegment = (segment: string): boolean => {
    let decoded = segment
    try {
        decoded = decodeURIComponent(segment)
    } catch {}
    return UUID_SEGMENT.test(decoded) || decoded.split(TOKEN_RUN_SEPARATORS).some(isOpaqueRun)
}

const redactOpaquePathSegments = (pathname: string): string =>
    pathname
        .split('/')
        .map((segment) => (isOpaquePathSegment(segment) ? OPAQUE_PATH_SEGMENT_PLACEHOLDER : segment))
        .join('/')

export const normalizeClickUrl = (link: string): string => {
    try {
        const url = new URL(link)
        if (!url.host) {
            return link.slice(0, MAX_LINK_URL_LENGTH)
        }
        const path = redactOpaquePathSegments(url.pathname)
        return `${url.protocol}//${url.host}${path}`.replace(/\/$/, '').slice(0, MAX_LINK_URL_LENGTH)
    } catch {
        return link.slice(0, MAX_LINK_URL_LENGTH)
    }
}

export const LINK_INSTANCE_SEPARATOR = '|'

export const buildLinkInstanceId = (actionId: string, linkIndex: string, normalizedUrl: string): string =>
    [actionId, linkIndex, normalizedUrl].join(LINK_INSTANCE_SEPARATOR)

export const formatSesEventLogs = (rec: SesEventRecord): SesEventLogLine[] => {
    switch (rec.eventType) {
        case 'Bounce': {
            const bounceType = rec.bounce.bounceType
            const level: SesEventLogLine['level'] = bounceType === 'Permanent' ? 'error' : 'warn'
            return rec.bounce.bouncedRecipients.map((r) => {
                const diag = r.diagnosticCode ? sanitizeSesField(r.diagnosticCode) : ''
                const statusSuffix = r.status && !diag.includes(r.status) ? ` (${sanitizeSesField(r.status)})` : ''
                const diagPart = diag ? `, ${diag}` : ''
                return {
                    level,
                    message: `${bounceType} bounce to ${sanitizeSesField(r.emailAddress)}${diagPart}${statusSuffix}`,
                }
            })
        }
        case 'Complaint': {
            const feedback = rec.complaint.complaintFeedbackType
                ? `, feedback type: ${sanitizeSesField(rec.complaint.complaintFeedbackType)}`
                : ''
            return rec.complaint.complainedRecipients.map((r) => ({
                level: 'warn',
                message: `Complaint from ${sanitizeSesField(r.emailAddress)}${feedback}`,
            }))
        }
        case 'RenderingFailure': {
            const tmpl = rec.renderingFailure.templateName
                ? ` for template ${sanitizeSesField(rec.renderingFailure.templateName)}`
                : ''
            return [
                {
                    level: 'error',
                    message: `Rendering failure${tmpl}: ${sanitizeSesField(rec.renderingFailure.errorMessage)}`,
                },
            ]
        }
        case 'Reject': {
            const reason = rec.reject?.reason ? `: ${sanitizeSesField(rec.reject.reason)}` : ''
            return [
                {
                    level: 'error',
                    message: `Message rejected by SES${reason}`,
                },
            ]
        }
        default:
            return []
    }
}

const UNSIGNED_RAW_DELIVERY = { status: 403, body: { error: 'Unsigned raw delivery not allowed' } }

export class SesWebhookHandler extends SnsEnvelopeVerifier {
    constructor(
        private trackingCodeSigner: EmailTrackingCodeSigner,
        allowedTopicArns: string[] = []
    ) {
        super(allowedTopicArns)
    }

    async verifyDelivery(body: unknown): Promise<{ status: number; body: unknown } | { envelope: SnsEnvelope }> {
        const check = await this.verifyEnvelope(body, { verifySignature: true })
        if (check.kind === 'reject') {
            return { status: check.status, body: { error: check.error } }
        }
        if (check.kind === 'ack') {
            return { status: 200, body: { ok: true } }
        }
        return check.parsed.mode === 'sns'
            ? { envelope: redactSensitiveNotification(check.parsed.envelope) }
            : UNSIGNED_RAW_DELIVERY
    }

    async handleWebhook(opts: {
        body: any
        headers?: Record<string, string | string[] | undefined>
        verifySignature?: boolean
    }): Promise<{
        status: number
        body: unknown
        metrics?: {
            functionId?: string
            invocationId?: string
            actionId?: string
            parentRunId?: string
            distinctId?: string
            teamId?: string
            metricName: MinimalAppMetric['metric_name']
            instanceIdOverride?: string
            properties?: Record<string, any>
            timestamp?: string
            workflowVersion?: number
        }[]
        logEntries?: {
            functionId?: string
            invocationId?: string
            actionId?: string
            parentRunId?: string
            teamId?: string
            level: SesEventLogLine['level']
            message: string
        }[]
        transientBounceRecipients?: {
            teamId?: string
            emailAddresses: string[]
            diagnostic?: string
            bounceTimestamp?: string
        }[]
        hardBounceRecipients?: {
            teamId?: string
            emailAddresses: string[]
            diagnostic?: string
            nonexistentAddresses?: string[]
            bounceTimestamp?: string
        }[]
        complainedRecipients?: {
            teamId?: string
            emailAddresses: string[]
            feedbackType?: string
        }[]
        deliveredRecipients?: {
            teamId?: string
            emailAddresses: string[]
            timestamp?: string
            clearsGlobalHardBounces?: boolean
        }[]
        emailStatusUpdates?: SesEmailStatusUpdate[]
    }> {
        const verdict = await this.verify(opts.body, { verifySignature: opts.verifySignature ?? false })
        if (verdict.kind === 'reject') {
            return { status: verdict.status, body: { error: verdict.error } }
        }
        if (verdict.kind === 'ack') {
            return { status: 200, body: { ok: true } }
        }
        const records = verdict.records

        const metrics: {
            functionId?: string
            invocationId?: string
            actionId?: string
            parentRunId?: string
            distinctId?: string
            teamId?: string
            metricName: MinimalAppMetric['metric_name']
            instanceIdOverride?: string
            properties?: Record<string, any>
            timestamp?: string
            workflowVersion?: number
        }[] = []
        const logEntries: {
            functionId?: string
            invocationId?: string
            actionId?: string
            parentRunId?: string
            teamId?: string
            level: SesEventLogLine['level']
            message: string
        }[] = []
        const transientBounceRecipients: {
            teamId?: string
            emailAddresses: string[]
            diagnostic?: string
            bounceTimestamp?: string
        }[] = []
        const hardBounceRecipients: {
            teamId?: string
            emailAddresses: string[]
            diagnostic?: string
            nonexistentAddresses?: string[]
            bounceTimestamp?: string
        }[] = []
        const complainedRecipients: {
            teamId?: string
            emailAddresses: string[]
            feedbackType?: string
        }[] = []
        const deliveredRecipients: {
            teamId?: string
            emailAddresses: string[]
            timestamp?: string
            clearsGlobalHardBounces?: boolean
        }[] = []
        const fromTrustedTopic = verdict.fromEnvelope && this.allowedTopicArns.size > 0
        const emailStatusUpdates: SesEmailStatusUpdate[] = []

        for (const rec of records) {
            logger.info('[SesWebhookHandler] processing record', {
                eventType: rec.eventType,
                messageId: rec.mail.messageId,
            })
            const headerValue = rec.mail.headers?.find(
                (h) => h.name.toLowerCase() === TRACKING_CODE_HEADER_NAME.toLowerCase()
            )?.value
            const tagValue = rec.mail.tags?.ph_id?.[0]
            const rawCode = headerValue ?? tagValue ?? ''
            const parsedCode = this.trackingCodeSigner.parse(rawCode)
            if (parsedCode) {
                trackingCodeFormatCounter.inc({ format: parsedCode.format, source: 'ses' })
            }
            const { functionId, invocationId, teamId, actionId, parentRunId, distinctId, isTest, workflowVersion } =
                parsedCode || {}

            if (!functionId && !invocationId) {
                const reason = rawCode === '' ? 'missing' : 'invalid'
                sesUnattributedEventsCounter.inc({ event_type: rec.eventType, reason })
                logger.error('[SesWebhookHandler] handleWebhook: No functionId or invocationId found', {
                    eventType: rec.eventType,
                    messageId: rec.mail.messageId,
                    reason,
                })
                continue
            }

            const metricName = EVENT_TYPE_TO_METRIC_NAME[rec.eventType]
            if (metricName && !isTest && (rec.eventType !== 'Delivery' || countsAsDelivered(rec))) {
                const isSensitive = isSensitiveMail(rec.mail)
                const properties: Record<string, any> = {
                    $email_to: rec.mail.destination?.[0],
                    $email_message_id: rec.mail.messageId,
                    ...(isSensitive ? {} : { $email_subject: rec.mail.commonHeaders?.subject }),
                    ...(isTransactionalMail(rec.mail)
                        ? { $email_transactional: true, ...sentTransactionalEmailIdentity(rec.mail.tags) }
                        : {}),
                }

                let timestamp: string | undefined
                let clickLink: RecordedClickLink | undefined
                if ('open' in rec && rec.open) {
                    timestamp = rec.open.timestamp
                } else if ('click' in rec && rec.click) {
                    timestamp = rec.click.timestamp
                    clickLink = recordedClickLink(isSensitive, rec.click.link)
                    properties.$link_url = clickLink.eventUrl
                    const linkIndex = rec.click.linkTags?.[SES_LINK_INDEX_TAG]?.[0]
                    if (linkIndex !== undefined) {
                        properties.$link_index = linkIndex
                    }
                } else if ('delivery' in rec && rec.delivery) {
                    timestamp = rec.delivery.timestamp
                } else if ('bounce' in rec && rec.bounce) {
                    timestamp = rec.bounce.timestamp
                    properties.$bounce_type = BOUNCE_TYPE_TO_EVENT_PROPERTY[rec.bounce.bounceType]
                    if (rec.bounce.bounceSubType) {
                        properties.$bounce_sub_type = rec.bounce.bounceSubType
                    }
                } else if ('complaint' in rec && rec.complaint) {
                    timestamp = rec.complaint.timestamp
                    if (rec.complaint.complaintFeedbackType) {
                        properties.$complaint_feedback_type = rec.complaint.complaintFeedbackType
                    }
                }
                timestamp = timestamp ?? rec.mail.timestamp

                metrics.push({
                    functionId,
                    invocationId,
                    actionId,
                    parentRunId,
                    distinctId,
                    teamId,
                    metricName,
                    properties,
                    timestamp,
                    workflowVersion,
                })

                if (rec.eventType === 'Click' && actionId && clickLink) {
                    metrics.push({
                        functionId,
                        invocationId,
                        actionId,
                        parentRunId,
                        distinctId,
                        teamId,
                        metricName: 'email_link_clicked_by_link',
                        instanceIdOverride: buildLinkInstanceId(
                            actionId,
                            rec.click.linkTags?.[SES_LINK_INDEX_TAG]?.[0] ?? '',
                            clickLink.perLinkUrl
                        ),
                        timestamp,
                        workflowVersion,
                    })
                }

                if (rec.eventType === 'Bounce') {
                    metrics.push({
                        functionId,
                        invocationId,
                        actionId,
                        parentRunId,
                        distinctId,
                        teamId,
                        metricName: BOUNCE_TYPE_TO_METRIC_NAME[rec.bounce.bounceType],
                        properties,
                        timestamp,
                        workflowVersion,
                    })
                }
            }

            const safeActionId = actionId && /^[a-zA-Z0-9_-]+$/.test(actionId) ? actionId : undefined
            for (const line of isTest ? [] : formatSesEventLogs(rec)) {
                const prefix = safeActionId ? `[Action:${safeActionId}] ` : ''
                logEntries.push({
                    functionId,
                    invocationId,
                    actionId,
                    parentRunId,
                    teamId,
                    level: line.level,
                    message: `${prefix}${line.message}`,
                })
            }

            const codeIsTrusted = parsedCode?.format === 'signed'

            const suppressionAllowed = teamId && codeIsTrusted && !isTest

            if (suppressionAllowed && rec.eventType === 'Bounce' && rec.bounce.bounceType === 'Permanent') {
                const bounced = sentToRecipients(rec, rec.bounce.bouncedRecipients)
                if (bounced.length > 0) {
                    const diagnostic = bounced.find((r) => r.diagnosticCode)?.diagnosticCode
                    const nonexistentAddresses = fromTrustedTopic
                        ? nonexistentRecipients({ ...rec.bounce, bouncedRecipients: bounced })
                        : []
                    hardBounceRecipients.push({
                        teamId,
                        emailAddresses: bounced.map((r) => r.emailAddress),
                        diagnostic,
                        ...(nonexistentAddresses.length > 0
                            ? { nonexistentAddresses, bounceTimestamp: rec.bounce.timestamp }
                            : {}),
                    })
                }
            }

            if (suppressionAllowed && rec.eventType === 'Bounce' && rec.bounce.bounceType === 'Transient') {
                const bounced = sentToRecipients(rec, rec.bounce.bouncedRecipients)
                if (bounced.length > 0) {
                    const diagnostic = bounced.find((r) => r.diagnosticCode)?.diagnosticCode
                    transientBounceRecipients.push({
                        teamId,
                        emailAddresses: bounced.map((r) => r.emailAddress),
                        diagnostic,
                        bounceTimestamp: rec.bounce.timestamp,
                    })
                }
            }

            if (
                suppressionAllowed &&
                rec.eventType === 'Complaint' &&
                rec.complaint.complaintFeedbackType?.toLowerCase() !== 'not-spam'
            ) {
                const complained = sentToRecipients(rec, rec.complaint.complainedRecipients)
                if (complained.length > 0) {
                    complainedRecipients.push({
                        teamId,
                        emailAddresses: complained.map((r) => r.emailAddress),
                        feedbackType: rec.complaint.complaintFeedbackType,
                    })
                }
            }

            if (suppressionAllowed && rec.eventType === 'Delivery') {
                const emails = (rec.delivery.recipients ?? []).flatMap((entry) => reportedMailbox(entry) ?? [])
                if (emails.length > 0) {
                    deliveredRecipients.push({
                        teamId,
                        emailAddresses: emails,
                        timestamp: rec.delivery.timestamp,
                        ...(fromTrustedTopic ? { clearsGlobalHardBounces: true } : {}),
                    })
                }
            }

            if (suppressionAllowed && invocationId && isTransactionalMail(rec.mail)) {
                const update = resolveEmailStatusUpdate(rec)
                if (update) {
                    const createdMs = this.trackingCodeSigner.verifyMessageCreatedHeaderValue(
                        invocationId,
                        rec.mail.headers?.find(
                            (h) => h.name.toLowerCase() === MESSAGE_CREATED_HEADER_NAME.toLowerCase()
                        )?.value
                    )
                    emailStatusUpdates.push({
                        teamId,
                        invocationId,
                        ...update,
                        ...(createdMs === undefined ? {} : { messageCreatedAtMs: createdMs }),
                    })
                }
            }
        }

        return {
            status: 200,
            body: { ok: true },
            metrics,
            logEntries,
            transientBounceRecipients,
            hardBounceRecipients,
            complainedRecipients,
            deliveredRecipients,
            emailStatusUpdates,
        }
    }
}
