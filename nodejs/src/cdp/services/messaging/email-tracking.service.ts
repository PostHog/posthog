import { DateTime } from 'luxon'
import { Counter } from 'prom-client'
import express from 'ultimate-express'

import { HogFlow } from '~/cdp/schema/hogflow'
import {
    CyclotronJobInvocationHogFunction,
    HogFunctionType,
    LogEntry,
    LogEntryLevel,
    MinimalAppMetric,
} from '~/cdp/types'
import { ModifiedRequest } from '~/common/api/router'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { RedisV2 } from '~/common/redis/redis-v2'
import { isDevEnv, isTestEnv } from '~/common/utils/env-utils'
import { parseJSON } from '~/common/utils/json-parse'
import { logger, serializeError } from '~/common/utils/logger'

import { SES_WEBHOOKS_OUTPUT, SesWebhooksOutput } from '../../outputs/outputs'
import { CapturedEventsService } from '../captured-events/captured-events.service'
import { HogFlowManagerService } from '../hogflows/hogflow-manager.service'
import { isClickTrackingEnabled } from '../hogflows/hogflow-sensitivity'
import { HogFunctionManagerService } from '../managers/hog-function-manager.service'
import { TeamWorkflowsConfigService } from '../managers/team-workflows-config.service'
import { HogFunctionMonitoringService } from '../monitoring/hog-function-monitoring.service'
import { EmailStatusService } from './email-status.service'
import { EmailSuppressionService } from './email-suppression.service'
import { escapeHtml } from './helpers/escape-html'
import { replaceHrefAnchors } from './helpers/href-anchors'
import { hasClickTrackingOptOut, hasSesNoTrack } from './helpers/link-tags'
import { Attribute, readOpeningTagOrCut } from './helpers/opening-tag'
import { SES_LINK_INDEX_TAG, SesWebhookHandler } from './helpers/ses'
import { SnsEnvelope } from './helpers/sns-envelope'
import { EmailTrackingCodeSigner, trackingCodeFormatCounter } from './helpers/tracking-code'

export const PIXEL_GIF = Buffer.from('R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw==', 'base64')

export type EmailTrackingMode = 'redirect' | 'ses'

const addAttributeToOpeningTag = (openingTag: string, attribute: string): string => {
    if (!openingTag.endsWith('>')) {
        return openingTag
    }
    const attributes = openingTag.slice(0, -1)
    const withoutSelfClose = /[\t\n\f\r "']\/$/.test(attributes) ? attributes.slice(0, -1) : attributes
    return `${withoutSelfClose.trimEnd()} ${attribute}>`
}

const replaceAttribute = (html: string, attribute: Attribute, replacement: string): string =>
    html.slice(0, attribute.start) + replacement + html.slice(attribute.end)

const withSesLinkIndexTag = (openingTag: string, attributes: Attribute[], linkIndex: number): string => {
    const tag = `${SES_LINK_INDEX_TAG}:${linkIndex}`
    const existing = attributes.find(({ name }) => name === 'ses:tags')
    if (!existing) {
        return addAttributeToOpeningTag(openingTag, `ses:tags="${tag}"`)
    }
    const value = (existing.value ?? '').replaceAll('"', '&quot;')
    return replaceAttribute(openingTag, existing, `ses:tags="${value ? `${value};` : ''}${tag}"`)
}

const trackingEventsCounter = new Counter({
    name: 'email_tracking_events_total',
    help: 'Total number of email tracking events received',
    labelNames: ['event_type', 'source'],
})

const emailTrackingErrorsCounter = new Counter({
    name: 'email_tracking_errors_total',
    help: 'Total number of email tracking processing errors',
    labelNames: ['error_type', 'source'],
})

const emailTrackingLogSkipsCounter = new Counter({
    name: 'email_tracking_log_skips_total',
    help: 'Total number of email tracking log entries skipped (expected, non-error)',
    labelNames: ['reason', 'source'],
})

export const sesQueuedNotificationsCounter = new Counter({
    name: 'email_tracking_ses_queued_notifications_total',
    help: 'SES notifications through the queue, by stage: queued, then recorded, redelivered, skipped, or failed for a retry',
    labelNames: ['stage'],
})

const countSesWebhookError = (error: Error): void => {
    emailTrackingErrorsCounter.inc({ error_type: error.name || 'unknown' })
    logger.error('[EmailService] handleWebhook: SES webhook error', { error: serializeError(error) })
}

export type SesRecordingOutcome =
    | { outcome: 'recorded'; body: unknown }
    | { outcome: 'rejected'; status: number; body: unknown }

const ENGAGEMENT_PERSON_METRICS: Partial<Record<MinimalAppMetric['metric_name'], MinimalAppMetric['metric_name'][]>> = {
    email_opened: ['email_opened_by_person'],
    email_link_clicked: ['email_opened_by_person', 'email_clicked_by_person'],
}
const ENGAGEMENT_PEOPLE_TTL_SECONDS = 30 * 24 * 60 * 60
const ENGAGEMENT_REDIS_TIMEOUT_MS = 500
const ENGAGEMENT_PEOPLE_SCRIPT = `
local grew = {}
for index = 1, #KEYS, 2 do
    redis.call('PFADD', KEYS[index], ARGV[1])
    local total = redis.call('PFCOUNT', KEYS[index])
    local reported = tonumber(redis.call('GET', KEYS[index + 1]) or '0')
    redis.call('SET', KEYS[index + 1], math.max(total, reported), 'EX', ARGV[2])
    redis.call('EXPIRE', KEYS[index], ARGV[2])
    grew[#grew + 1] = math.max(total - reported, 0)
end
return grew
`

export const METRIC_NAME_TO_EVENT_NAME: Partial<Record<MinimalAppMetric['metric_name'], string>> = {
    email_sent: '$workflows_email_sent',
    email_failed: '$workflows_email_failed',
    email_delivered: '$workflows_email_delivered',
    email_opened: '$workflows_email_opened',
    email_link_clicked: '$workflows_email_link_clicked',
    email_bounced: '$workflows_email_bounced',
    email_blocked: '$workflows_email_blocked',
}

export const resolveEmailEngagementDistinctId = (
    invocation: Pick<CyclotronJobInvocationHogFunction, 'state'>
): string | undefined => {
    return invocation.state?.globals?.event?.distinct_id || undefined
}

export const resolveEmailSendingAppSourceVersion = (
    invocation: CyclotronJobInvocationHogFunction
): { id: string; version: number } | undefined => {
    const version = invocation.state.renderedWorkflowVersion
    return version === undefined ? undefined : { id: invocation.functionId, version }
}

export const resolveEmailTrackingDistinctId = (
    invocation: Pick<CyclotronJobInvocationHogFunction, 'state' | 'hogFunction'>
): string | undefined => {
    return invocation.state?.send?.tracking.captureEngagement === false
        ? undefined
        : resolveEmailEngagementDistinctId(invocation)
}

const HTML_ENTITY_REGEX = /&(?:(amp|lt|gt|quot|apos|AMP|LT|GT|QUOT)|#(\d+)|#[xX]([0-9a-fA-F]+));/g
const NAMED_ENTITIES: Record<string, string> = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'" }

export const decodeHtmlEntitiesInHref = (value: string): string => {
    return value.replace(HTML_ENTITY_REGEX, (_match, named, dec, hex) => {
        if (named) {
            return NAMED_ENTITIES[named.toLowerCase()]
        }
        const code = dec ? parseInt(dec, 10) : parseInt(hex, 16)
        if (code < 0 || code > 0x10ffff) {
            return _match
        }
        return code >= 0xd800 && code <= 0xdfff ? '\uFFFD' : String.fromCodePoint(code)
    })
}

const isJavascriptHref = (href: string): boolean => {
    const url = href.replace(/[\t\n\r]/g, '')
    let start = 0
    while (start < url.length && (url.charCodeAt(start) <= 0x20 || /\s/.test(url[start]))) {
        start++
    }
    return url.slice(start, start + 'javascript:'.length).toLowerCase() === 'javascript:'
}

export const addTrackingToEmail = (
    html: string,
    invocation: CyclotronJobInvocationHogFunction,
    signer: EmailTrackingCodeSigner,
    isTest = false,
    mode: EmailTrackingMode = 'redirect'
): string => {
    const distinctId = isDevEnv() || isTestEnv() ? resolveEmailTrackingDistinctId(invocation) : undefined
    const trackingInvocation = { ...invocation, distinctId, workflowVersion: invocation.state.renderedWorkflowVersion }

    let anchorIndex = 0
    const allLinksOptedOut = !isClickTrackingEnabled(invocation)
    const redirectUrls = new Map<string, string>()

    html = replaceHrefAnchors(html, ({ html: m, href: rawHref }) => {
        const linkIndex = anchorIndex++
        const href = decodeHtmlEntitiesInHref(rawHref)
        if (isJavascriptHref(href)) {
            return m
        }
        const { attributes, end } = readOpeningTagOrCut(m, '<a'.length)
        const openingTag = m.slice(0, end + 1)
        const optedOut = allLinksOptedOut || hasClickTrackingOptOut(openingTag)

        if (mode === 'ses') {
            if (optedOut) {
                return hasSesNoTrack(openingTag)
                    ? m
                    : addAttributeToOpeningTag(openingTag, 'ses:no-track') + m.slice(openingTag.length)
            }
            return withSesLinkIndexTag(openingTag, attributes, linkIndex) + m.slice(openingTag.length)
        }

        if (optedOut) {
            return m
        }
        const tracked = redirectUrls.get(href) ?? signer.redirectUrl(trackingInvocation, href, isTest)
        redirectUrls.set(href, tracked)

        const hrefAttribute = attributes.find(({ name, value }) => name === 'href' && value !== null)!
        return replaceAttribute(m, hrefAttribute, `href="${tracked}"`)
    })

    if (mode === 'ses') {
        return html
    }
    const pixelUrl = signer.pixelUrl(trackingInvocation, isTest)
    return html.replace('</body>', `<img src="${pixelUrl}" style="display: none;" /></body>`)
}

const REDIRECT_CONFIRMATION_PAGE_HEADERS = {
    'Content-Type': 'text/html; charset=utf-8',
    'X-Content-Type-Options': 'nosniff',
    'Cache-Control': 'no-store',
    'Content-Security-Policy':
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    'Referrer-Policy': 'no-referrer',
}

const CONFIRMABLE_PROTOCOLS = new Set(['http:', 'https:', 'mailto:', 'tel:'])

export const UNSIGNED_REDIRECT_SUNSET = Date.parse('2027-02-11T00:00:00Z')

const renderRedirectConfirmationPage = (target: string): string | null => {
    let url: URL
    try {
        url = new URL(target)
    } catch {
        return null
    }
    if (!CONFIRMABLE_PROTOCOLS.has(url.protocol)) {
        return null
    }
    if (url.username || url.password) {
        return null
    }
    const href = escapeHtml(url.href)
    const destination = escapeHtml(url.host || url.href)
    return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Confirm the link</title>
<style>body{font-family:ui-sans-serif,system-ui,-apple-system,sans-serif;max-width:560px;margin:4rem auto;padding:0 1rem;line-height:1.5;color:#111}.url{word-break:break-all;color:#555}</style>
</head>
<body>
<h1>Confirm the link</h1>
<p>This link goes to <strong>${destination}</strong>. Continue only if you trust it.</p>
<p class="url">${href}</p>
<p><a href="${href}" rel="noreferrer">Continue to ${destination}</a></p>
</body>
</html>
`
}

export class EmailTrackingService {
    private sesWebhookHandler: SesWebhookHandler

    constructor(
        private hogFunctionManager: HogFunctionManagerService,
        private hogFlowManager: HogFlowManagerService,
        private hogFunctionMonitoringService: HogFunctionMonitoringService,
        private capturedEventsService: CapturedEventsService,
        private teamWorkflowsConfigService: TeamWorkflowsConfigService,
        private trackingCodeSigner: EmailTrackingCodeSigner,
        private emailSuppressionService: EmailSuppressionService,
        private emailStatusService: EmailStatusService | null,
        private engagementRedis: RedisV2 | null,
        private sesWebhooksOutputs: IngestionOutputs<SesWebhooksOutput>
    ) {
        const allowedTopicArns = (process.env.SES_ALLOWED_SNS_TOPIC_ARNS ?? '').split(',')
        this.sesWebhookHandler = new SesWebhookHandler(this.trackingCodeSigner, allowedTopicArns)
    }

    public async trackMetric({
        functionId,
        invocationId,
        actionId,
        parentRunId,
        distinctId,
        metricName,
        source,
        properties,
        timestamp,
        instanceIdOverride,
        deferFlush = false,
        workflowVersion,
        verifiedTeamId,
    }: {
        functionId?: string
        invocationId?: string
        actionId?: string
        parentRunId?: string
        distinctId?: string
        metricName: MinimalAppMetric['metric_name']
        source: 'direct' | 'ses'
        properties?: Record<string, unknown>
        timestamp?: string
        instanceIdOverride?: string
        deferFlush?: boolean
        workflowVersion?: number
        verifiedTeamId?: string
    }): Promise<void> {
        if (!functionId || !invocationId) {
            logger.error('[EmailTrackingService] trackMetric: Invalid custom ID', {
                functionId,
                invocationId,
                metricName,
            })
            emailTrackingErrorsCounter.inc({ error_type: 'invalid_custom_id', source })
            return
        }

        const [hogFunction, hogFlow] = await Promise.all([
            this.hogFunctionManager.getHogFunction(functionId).catch(() => null),
            this.getFeedbackHogFlows([functionId], source)
                .then((hogFlows) => hogFlows[functionId])
                .catch(() => null),
        ])

        let teamId = hogFunction?.team_id ?? hogFlow?.team_id
        let appSourceId = hogFunction?.id ?? hogFlow?.id

        if (!teamId || !appSourceId) {
            const fallbackTeamId = Number(verifiedTeamId)
            if (Number.isInteger(fallbackTeamId) && fallbackTeamId > 0) {
                logger.warn('[EmailTrackingService] trackMetric: recording for a deleted function or flow', {
                    functionId,
                    invocationId,
                    source,
                })
                emailTrackingErrorsCounter.inc({ error_type: 'hog_function_or_flow_deleted', source })
                teamId = fallbackTeamId
                appSourceId = functionId
            } else {
                logger.error('[EmailTrackingService] trackMetric: Hog function or flow not found', {
                    functionId,
                    invocationId,
                    source,
                })
                emailTrackingErrorsCounter.inc({ error_type: 'hog_function_or_flow_not_found', source })
                return
            }
        }

        try {
            await this.captureEngagementEvent({
                teamId,
                appSourceId,
                actionId,
                invocationId,
                distinctId,
                metricName,
                properties,
                timestamp,
                workflowVersion,
            })
        } catch (error) {
            if (source === 'ses') {
                throw error
            }
            logger.error('[EmailTrackingService] trackMetric: engagement event not captured', { error })
            emailTrackingErrorsCounter.inc({ error_type: 'engagement_event_not_captured', source })
        }
        const engagedPeople = parentRunId
            ? await this.newEngagedPeople(parentRunId, invocationId, metricName, source)
            : []

        this.hogFunctionMonitoringService.queueAppMetric(
            {
                team_id: teamId,
                app_source_id: parentRunId ?? appSourceId,
                instance_id: instanceIdOverride || actionId || invocationId,
                metric_name: metricName,
                metric_kind: 'email',
                count: 1,
                app_source_version:
                    hogFlow && workflowVersion !== undefined ? { id: hogFlow.id, version: workflowVersion } : undefined,
            },
            hogFlow ? 'hog_flow' : 'hog_function'
        )

        for (const { metric, count } of engagedPeople) {
            this.hogFunctionMonitoringService.queueAppMetric(
                {
                    team_id: teamId,
                    app_source_id: parentRunId ?? appSourceId,
                    instance_id: instanceIdOverride || actionId || invocationId,
                    metric_name: metric,
                    metric_kind: 'email',
                    count,
                },
                hogFlow ? 'hog_flow' : 'hog_function'
            )
        }

        if (!deferFlush) {
            await Promise.all([this.hogFunctionMonitoringService.flush(), this.capturedEventsService.flush()])
        }

        trackingEventsCounter.inc({ event_type: metricName, source })
        logger.debug('[EmailTrackingService] trackMetric: Email tracking event', {
            functionId,
            invocationId,
            metricName,
        })
    }

    private async captureEngagementEvent({
        teamId,
        appSourceId,
        actionId,
        invocationId,
        distinctId,
        metricName,
        properties,
        timestamp,
        workflowVersion,
    }: {
        teamId: number
        appSourceId: string
        actionId?: string
        invocationId: string
        distinctId?: string
        metricName: MinimalAppMetric['metric_name']
        properties?: Record<string, unknown>
        timestamp?: string
        workflowVersion?: number
    }): Promise<void> {
        const eventName = METRIC_NAME_TO_EVENT_NAME[metricName]
        if (
            !eventName ||
            !distinctId ||
            !(await this.teamWorkflowsConfigService.shouldCaptureEngagementEvents(teamId))
        ) {
            return
        }
        await this.capturedEventsService.queueEvent({
            team_id: teamId,
            event: eventName,
            distinct_id: distinctId,
            timestamp,
            properties: {
                $workflow_id: appSourceId,
                $workflow_action_id: actionId,
                $workflow_invocation_id: invocationId,
                ...(workflowVersion !== undefined ? { $workflow_version: workflowVersion } : {}),
                ...properties,
            },
        })
    }

    public async trackLogs(
        entries: {
            functionId?: string
            invocationId?: string
            parentRunId?: string
            level: LogEntryLevel
            message: string
        }[]
    ): Promise<void> {
        if (entries.length === 0) {
            return
        }

        const uniqueFunctionIds = Array.from(
            new Set(entries.map((e) => e.functionId).filter((id): id is string => Boolean(id)))
        )

        let hogFlows: Record<string, HogFlow | null> = {}
        try {
            hogFlows = await this.getFeedbackHogFlows(uniqueFunctionIds, 'ses')
        } catch (error) {
            logger.error('[EmailTrackingService] trackLogs: Failed to load hog flows', { error })
            emailTrackingErrorsCounter.inc({ error_type: 'hog_flow_lookup_failed', source: 'ses' })
            return
        }

        const now = DateTime.utc()
        const logEntries: LogEntry[] = []
        for (const entry of entries) {
            if (!entry.functionId || !entry.invocationId) {
                logger.error('[EmailTrackingService] trackLogs: Invalid custom ID', {
                    functionId: entry.functionId,
                    invocationId: entry.invocationId,
                })
                emailTrackingErrorsCounter.inc({ error_type: 'invalid_custom_id', source: 'ses' })
                continue
            }

            const hogFlow = hogFlows[entry.functionId]
            if (!hogFlow) {
                emailTrackingLogSkipsCounter.inc({ reason: 'non_flow', source: 'ses' })
                continue
            }

            logEntries.push({
                team_id: hogFlow.team_id,
                log_source: 'hog_flow',
                log_source_id: entry.parentRunId ?? hogFlow.id,
                instance_id: entry.invocationId,
                timestamp: now,
                level: entry.level,
                message: entry.message,
            })
        }

        if (logEntries.length === 0) {
            return
        }

        this.hogFunctionMonitoringService.queueLogs(logEntries, 'hog_flow')
    }

    public async flush(): Promise<void> {
        await Promise.all([
            this.hogFunctionMonitoringService.flush(),
            this.capturedEventsService.flush(),
            this.emailStatusService?.flush(),
        ])
    }

    public async handleSesWebhook(req: ModifiedRequest): Promise<{ status: number; message?: unknown }> {
        if (!req.body) {
            return { status: 403, message: 'Missing request body' }
        }
        let body: unknown
        try {
            body = parseJSON(req.body)
        } catch (error) {
            countSesWebhookError(error)
            throw error
        }
        return await this.queueSesNotification(body)
    }

    public async recordQueuedSesNotification(envelope: SnsEnvelope): Promise<SesRecordingOutcome> {
        const recording = await this.recordSesNotification(envelope)
        if (recording.outcome === 'recorded') {
            sesQueuedNotificationsCounter.inc({ stage: 'recorded' })
        } else {
            logger.error('[EmailTrackingService] Recording rejected a queued SES notification', {
                snsMessageId: envelope.MessageId,
                status: recording.status,
            })
            emailTrackingErrorsCounter.inc({ error_type: 'ses_queued_notification_rejected', source: 'ses' })
        }
        return recording
    }

    private async queueSesNotification(body: unknown): Promise<{ status: number; message?: unknown }> {
        let verified: Awaited<ReturnType<SesWebhookHandler['verifyDelivery']>>
        try {
            verified = await this.sesWebhookHandler.verifyDelivery(body)
        } catch (error) {
            countSesWebhookError(error)
            throw error
        }
        if ('status' in verified) {
            return { status: verified.status, message: verified.body }
        }
        try {
            await this.sesWebhooksOutputs.produce(SES_WEBHOOKS_OUTPUT, {
                key: Buffer.from(verified.envelope.MessageId),
                value: Buffer.from(JSON.stringify(verified.envelope)),
            })
        } catch (error) {
            emailTrackingErrorsCounter.inc({ error_type: 'ses_queue_failed', source: 'ses' })
            logger.error('[EmailTrackingService] Failed to queue SES notification', { error: serializeError(error) })
            throw error
        }
        sesQueuedNotificationsCounter.inc({ stage: 'queued' })
        return { status: 200, message: 'queued' }
    }

    private async recordSesNotification(envelope: SnsEnvelope): Promise<SesRecordingOutcome> {
        try {
            const {
                status,
                body,
                metrics,
                logEntries,
                transientBounceRecipients,
                hardBounceRecipients,
                complainedRecipients,
                deliveredRecipients,
                emailStatusUpdates,
            } = await this.sesWebhookHandler.handleWebhook({ body: envelope, verifySignature: false })
            if (status !== 200) {
                return { outcome: 'rejected', status, body }
            }

            for (const metric of metrics || []) {
                await this.trackMetric({
                    functionId: metric.functionId,
                    invocationId: metric.invocationId,
                    actionId: metric.actionId,
                    parentRunId: metric.parentRunId,
                    distinctId: metric.distinctId,
                    metricName: metric.metricName,
                    source: 'ses',
                    properties: metric.properties,
                    timestamp: metric.timestamp,
                    instanceIdOverride: metric.instanceIdOverride,
                    deferFlush: true,
                    workflowVersion: metric.workflowVersion,
                    verifiedTeamId: metric.teamId,
                })
            }

            try {
                await this.trackLogs(
                    (logEntries || []).map((entry) => ({
                        functionId: entry.functionId,
                        invocationId: entry.invocationId,
                        parentRunId: entry.parentRunId,
                        level: entry.level,
                        message: entry.message,
                    }))
                )
            } catch (error) {
                logger.error('[EmailTrackingService] handleSesWebhook: Failed to track logs', { error })
                emailTrackingErrorsCounter.inc({ error_type: 'track_logs_failed', source: 'ses' })
            }

            if (this.emailStatusService && emailStatusUpdates?.length) {
                for (const update of emailStatusUpdates) {
                    const teamId = parseInt(update.teamId, 10)
                    if (Number.isNaN(teamId)) {
                        continue
                    }
                    this.emailStatusService.queue({
                        teamId,
                        messageId: update.invocationId,
                        status: update.status,
                        reason: update.reason,
                        statusAt: new Date(update.timestamp),
                        messageCreatedAt:
                            update.messageCreatedAtMs === undefined ? undefined : new Date(update.messageCreatedAtMs),
                    })
                }
            }

            try {
                for (const { teamId, emailAddresses, timestamp, clearsGlobalHardBounces } of deliveredRecipients ||
                    []) {
                    const parsedTeamId = teamId ? parseInt(teamId, 10) : NaN
                    if (parsedTeamId && !isNaN(parsedTeamId)) {
                        await this.emailSuppressionService.recordDeliveries(parsedTeamId, emailAddresses, timestamp, {
                            clearGlobal: clearsGlobalHardBounces ?? false,
                        })
                    }
                }
                for (const { teamId, emailAddresses, diagnostic, bounceTimestamp } of transientBounceRecipients || []) {
                    const parsedTeamId = teamId ? parseInt(teamId, 10) : NaN
                    if (parsedTeamId && !isNaN(parsedTeamId)) {
                        await this.emailSuppressionService.recordTransientBounces(
                            parsedTeamId,
                            emailAddresses,
                            diagnostic,
                            bounceTimestamp,
                            { eventId: envelope.MessageId }
                        )
                    }
                }
                for (const {
                    teamId,
                    emailAddresses,
                    diagnostic,
                    nonexistentAddresses,
                    bounceTimestamp,
                } of hardBounceRecipients ?? []) {
                    const parsedTeamId = teamId ? parseInt(teamId, 10) : NaN
                    if (parsedTeamId && !isNaN(parsedTeamId)) {
                        await this.emailSuppressionService.recordHardBounces(parsedTeamId, emailAddresses, diagnostic)
                        if (nonexistentAddresses) {
                            await this.emailSuppressionService.recordGlobalHardBounces(
                                nonexistentAddresses,
                                bounceTimestamp
                            )
                        }
                    }
                }
                for (const { teamId, emailAddresses, feedbackType } of complainedRecipients || []) {
                    const parsedTeamId = teamId ? parseInt(teamId, 10) : NaN
                    if (parsedTeamId && !isNaN(parsedTeamId)) {
                        await this.emailSuppressionService.recordComplaints(parsedTeamId, emailAddresses, feedbackType)
                    }
                }
            } catch (error) {
                logger.error('[EmailTrackingService] Failed to update suppression list', { error })
                emailTrackingErrorsCounter.inc({ error_type: 'suppression_update_failed', source: 'ses' })
            }

            return { outcome: 'recorded', body }
        } catch (error) {
            countSesWebhookError(error)
            throw error
        }
    }

    private async getFeedbackHogFlows(
        ids: HogFlow['id'][],
        source: 'direct' | 'ses'
    ): Promise<Record<HogFlow['id'], HogFlow | null>> {
        const [onReplica, hogFunctions] = await Promise.all([
            this.hogFlowManager.getHogFlows(ids),
            this.hogFunctionManager.getHogFunctions(ids).catch((error): Record<string, HogFunctionType | null> => {
                logger.warn('[EmailTrackingService] Failed to load hog functions', { error })
                return {}
            }),
        ])
        const unknown = ids.filter((id) => !onReplica[id] && !hogFunctions[id])
        const onPrimary: Record<HogFlow['id'], HogFlow | null> =
            unknown.length > 0
                ? await this.hogFlowManager.getHogFlowsCheckingPrimaryOnMiss(unknown).catch((error) => {
                      logger.error('[EmailTrackingService] Failed to load hog flows from the primary', {
                          error,
                          ids: unknown,
                      })
                      emailTrackingErrorsCounter.inc({ error_type: 'hog_flow_lookup_failed', source })
                      return {}
                  })
                : {}
        return Object.fromEntries(ids.map((id) => [id, onReplica[id] ?? onPrimary[id] ?? null]))
    }

    private async newEngagedPeople(
        parentRunId: string,
        invocationId: string,
        metricName: MinimalAppMetric['metric_name'],
        source: 'direct' | 'ses'
    ): Promise<{ metric: MinimalAppMetric['metric_name']; count: number }[]> {
        const metrics = ENGAGEMENT_PERSON_METRICS[metricName]
        if (!metrics || !this.engagementRedis) {
            return []
        }
        const keys = metrics.flatMap((metric) => {
            const key = `@posthog/email-engagement-people/{${parentRunId}}/${metric}`
            return [key, `${key}/reported`]
        })
        let timer: NodeJS.Timeout | undefined
        const grew = await Promise.race([
            this.engagementRedis
                .useClient(
                    { name: 'email-engagement-people', failOpen: true },
                    (client) =>
                        client.eval(
                            ENGAGEMENT_PEOPLE_SCRIPT,
                            keys.length,
                            ...keys,
                            invocationId,
                            ENGAGEMENT_PEOPLE_TTL_SECONDS
                        ) as Promise<number[]>
                )
                .catch(() => null),
            new Promise<null>((resolve) => {
                timer = setTimeout(() => resolve(null), ENGAGEMENT_REDIS_TIMEOUT_MS)
            }),
        ])
        clearTimeout(timer)
        if (!grew) {
            emailTrackingErrorsCounter.inc({ error_type: 'engagement_people_not_counted', source })
            return []
        }
        return metrics.map((metric, index) => ({ metric, count: grew[index] })).filter(({ count }) => count > 0)
    }

    private parseTrackingParams(query: Record<string, any>): {
        functionId?: string
        invocationId?: string
        actionId?: string
        parentRunId?: string
        distinctId?: string
        workflowVersion?: number
    } {
        if (query.ph_id) {
            const parsed = this.trackingCodeSigner.parse(query.ph_id as string)
            if (parsed) {
                trackingCodeFormatCounter.inc({ format: parsed.format, source: 'tracking' })
            }
            return {
                functionId: parsed?.functionId,
                invocationId: parsed?.invocationId,
                actionId: parsed?.actionId,
                parentRunId: parsed?.parentRunId,
                distinctId: parsed?.distinctId,
                workflowVersion: parsed?.workflowVersion,
            }
        }
        return {
            functionId: query.ph_fn_id as string | undefined,
            invocationId: query.ph_inv_id as string | undefined,
        }
    }

    public handleEmailTrackingPixel(req: ModifiedRequest, res: express.Response): void {
        res.status(200).set('Content-Type', 'image/gif').send(PIXEL_GIF)

        if (isDevEnv() || isTestEnv()) {
            const params = this.parseTrackingParams(req.query as Record<string, any>)
            void this.trackMetric({ ...params, metricName: 'email_opened', source: 'direct' }).catch((error) => {
                logger.error('[EmailTrackingService] handleEmailTrackingPixel: trackMetric failed', { error })
            })
        }
    }

    public handleEmailTrackingRedirect(req: ModifiedRequest, res: express.Response): void {
        const { target, ph_id, ph_sig } = req.query

        if (typeof target !== 'string' || !target) {
            res.status(404).send('Not found')
            return
        }

        const isSignedTarget =
            typeof ph_id === 'string' &&
            typeof ph_sig === 'string' &&
            this.trackingCodeSigner.verifyRedirectTarget(ph_id, target, ph_sig)

        if (isSignedTarget) {
            res.redirect(target)
        } else {
            const page = Date.now() < UNSIGNED_REDIRECT_SUNSET ? renderRedirectConfirmationPage(target) : null
            if (!page) {
                res.status(404).send('Not found')
                return
            }
            res.status(200).set(REDIRECT_CONFIRMATION_PAGE_HEADERS).send(page)
        }

        if (isDevEnv() || isTestEnv()) {
            const params = this.parseTrackingParams(req.query as Record<string, any>)
            void this.trackMetric({ ...params, metricName: 'email_link_clicked', source: 'direct' }).catch((error) => {
                logger.error('[EmailTrackingService] handleEmailTrackingRedirect: trackMetric failed', { error })
            })
        }
    }
}
