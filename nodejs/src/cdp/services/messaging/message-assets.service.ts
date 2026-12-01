import { Counter, Gauge } from 'prom-client'

import {
    CyclotronInvocationQueueParametersEmailType,
    CyclotronInvocationQueueParametersSendPushNotificationType,
    PushNotificationPayloadType,
} from '~/cdp/schema/cyclotron'
import { MESSAGE_ASSETS_OUTPUT, MessageAssetsOutput } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { safeClickhouseString } from '~/common/utils/db/utils'
import { logger } from '~/common/utils/logger'
import { captureException } from '~/common/utils/posthog'

import { CyclotronJobInvocationHogFunction, CyclotronJobInvocationResult, MessageAssetRow } from '../../types'
import { isSensitiveMessage } from '../hogflows/hogflow-sensitivity'
import { resolveEmailEngagementDistinctId } from './email-tracking.service'
import { escapeHtml } from './helpers/escape-html'

export type { MessageAssetRow } from '../../types'

const counterMessageAssetsCaptured = new Counter({
    name: 'cdp_message_assets_captured',
    help: 'Sent-email assets produced to the message_assets Kafka topic (ClickHouse-backed).',
    labelNames: ['kind'],
})

const counterMessageAssetsFailed = new Counter({
    name: 'cdp_message_assets_failed',
    help: 'Asset captures that failed at Kafka produce and were dropped. Best-effort like logs/metrics — watch this counter to size the gap between sends and Assets-tab rows.',
})

const counterMessageAssetsTruncated = new Counter({
    name: 'cdp_message_assets_truncated',
    help: 'Sent-email assets whose rendered body exceeded the Kafka message-size budget. A placeholder is captured so the "View email" chip still works, but the original body is not viewable.',
})

const messageAssetsPendingRows = new Gauge({
    name: 'cdp_message_assets_pending_rows',
    help: 'Message-asset rows queued in-memory waiting for the next flush. Resets to 0 after each flush.',
})

const microsecondsSinceEpoch = (): string => {
    const ms = BigInt(Date.now())
    const subMs = BigInt(Math.floor((performance.now() % 1) * 1000))
    return (ms * 1000n + subMs).toString()
}

const isoMicroseconds = (date: Date): string => {
    return date.toISOString().replace('T', ' ').replace('Z', '000')
}

const wrapPlainTextAsHtml = (text: string): string => {
    const escaped = escapeHtml(text)
    return `<!doctype html><meta charset="utf-8"><pre style="white-space:pre-wrap;font-family:ui-monospace,Menlo,monospace;margin:0;padding:1rem">${escaped}</pre>`
}

const MAX_HTML_BYTES = 4 * 1024 * 1024

const renderPushPreviewHtml = (payload: PushNotificationPayloadType): string => {
    const image = payload.image
        ? `<img src="${escapeHtml(payload.image)}" alt="" style="width:100%;max-height:180px;object-fit:cover;border-radius:8px;margin-top:8px">`
        : ''
    const subtitle = payload.apns?.subtitle
        ? `<div style="font-size:15px;font-weight:600;color:#111;margin-bottom:2px">${escapeHtml(payload.apns.subtitle)}</div>`
        : ''
    const body = payload.body
        ? // nosemgrep: javascript.express.security.injection.raw-html-format.raw-html-format
          `<div style="font-size:14px;line-height:1.4;color:#2d2d2d">${escapeHtml(payload.body)}</div>`
        : ''
    // nosemgrep: javascript.express.security.injection.raw-html-format.raw-html-format
    return `<!doctype html><meta charset="utf-8"><div style="font-family:ui-sans-serif,system-ui,-apple-system,sans-serif;padding:1rem;max-width:420px;margin:1rem auto"><div style="background:#f4f4f5;border-radius:14px;padding:12px 14px"><div style="font-size:15px;font-weight:600;color:#111;margin-bottom:2px">${escapeHtml(payload.title ?? '')}</div>${subtitle}${body}${image}</div></div>`
}

const oversizedPlaceholderHtml = (bytes: number): string => {
    const mb = (bytes / 1024 / 1024).toFixed(1)
    return `<!doctype html><meta charset="utf-8"><div style="padding:1rem;font-family:ui-sans-serif,system-ui,sans-serif;color:#555;max-width:640px;margin:2rem auto"><h3 style="margin:0 0 0.5rem">Email too large to capture</h3><p style="margin:0">The rendered email was ${mb}&nbsp;MB, which exceeds the ${MAX_HTML_BYTES / 1024 / 1024}&nbsp;MB capture limit. The send itself succeeded — this placeholder is stored so the &ldquo;View email&rdquo; link works, but the original body is not viewable here.</p></div>`
}

const SENSITIVE_PLACEHOLDER_HTML = `<!doctype html><meta charset="utf-8"><div style="padding:1rem;font-family:ui-sans-serif,system-ui,sans-serif;color:#555;max-width:640px;margin:2rem auto"><h3 style="margin:0 0 0.5rem">Email body not stored</h3><p style="margin:0">This email was sent. It's marked sensitive, so PostHog doesn't keep a copy of its content.</p></div>`

const SENSITIVE_PUSH_PLACEHOLDER_HTML = `<!doctype html><meta charset="utf-8"><div style="padding:1rem;font-family:ui-sans-serif,system-ui,sans-serif;color:#555;max-width:640px;margin:2rem auto"><h3 style="margin:0 0 0.5rem">Notification content not stored</h3><p style="margin:0">This push notification was sent. Its step is marked sensitive, so PostHog doesn't keep a copy of its content.</p></div>`

const sensitivePushTitle = (invocation: CyclotronJobInvocationHogFunction): string => {
    const title = invocation.hogFunction.inputs?.title?.value
    return typeof title === 'string' && title ? title : 'Title not stored'
}

const sensitiveSubject = (invocation: CyclotronJobInvocationHogFunction): string => {
    const subject = invocation.hogFunction.inputs?.email?.value?.subject
    return typeof subject === 'string' ? subject : 'Subject not stored'
}

export class MessageAssetsService {
    private queuedRows: MessageAssetRow[] = []

    constructor(private outputs: IngestionOutputs<MessageAssetsOutput>) {}

    buildRowForEmail(
        invocation: CyclotronJobInvocationHogFunction,
        params: CyclotronInvocationQueueParametersEmailType
    ): MessageAssetRow | null {
        if (!invocation.state.actionId) {
            return null
        }
        const body = params.html || (params.text ? wrapPlainTextAsHtml(params.text) : '')
        if (!body) {
            return null
        }
        const bodyBytes = Buffer.byteLength(body, 'utf8')
        const sensitive = isSensitiveMessage(invocation)
        let html = body
        if (sensitive) {
            html = SENSITIVE_PLACEHOLDER_HTML
        } else if (bodyBytes > MAX_HTML_BYTES) {
            counterMessageAssetsTruncated.inc()
            html = oversizedPlaceholderHtml(bodyBytes)
        }
        return {
            team_id: invocation.teamId,
            function_kind: 'hog_flow',
            function_id: invocation.functionId,
            parent_run_id: invocation.parentRunId ?? '',
            invocation_id: invocation.id,
            action_id: invocation.state.actionId ?? '',
            kind: 'email',
            distinct_id: resolveEmailEngagementDistinctId(invocation) ?? '',
            person_id: invocation.state.globals.person?.id ?? '',
            recipient: params.to.email,
            subject: sensitive ? sensitiveSubject(invocation) : params.subject,
            status: 'sent',
            sent_at: isoMicroseconds(new Date()),
            version: microsecondsSinceEpoch(),
            is_deleted: 0,
            html,
        }
    }

    buildRowForPush(
        invocation: CyclotronJobInvocationHogFunction,
        params: CyclotronInvocationQueueParametersSendPushNotificationType,
        platforms: string[],
        recipient: { distinctId: string; personId: string | undefined }
    ): MessageAssetRow | null {
        if (!invocation.state.actionId) {
            return null
        }
        const payload = params.payload
        if (payload?.delivery === 'silent') {
            return null
        }
        if (!payload?.title && !payload?.body) {
            return null
        }
        if (platforms.length === 0) {
            return null
        }
        const sensitive = invocation.hogFunction.metadata?.sensitive === true
        return {
            team_id: invocation.teamId,
            function_kind: 'hog_flow',
            function_id: invocation.functionId,
            parent_run_id: invocation.parentRunId ?? '',
            invocation_id: invocation.id,
            action_id: invocation.state.actionId ?? '',
            kind: 'push',
            distinct_id: recipient.distinctId,
            person_id: recipient.personId ?? '',
            recipient: recipient.distinctId,
            subject: sensitive ? sensitivePushTitle(invocation) : (payload.title ?? ''),
            status: 'sent',
            sent_at: isoMicroseconds(new Date()),
            version: microsecondsSinceEpoch(),
            is_deleted: 0,
            html: sensitive ? SENSITIVE_PUSH_PLACEHOLDER_HTML : renderPushPreviewHtml(payload),
        }
    }

    queueInvocationResults(results: CyclotronJobInvocationResult[]): void {
        for (const result of results) {
            if (!result.messageAssets || result.messageAssets.length === 0) {
                continue
            }
            for (const row of result.messageAssets) {
                this.queuedRows.push(row)
            }
        }
        messageAssetsPendingRows.set(this.queuedRows.length)
    }

    async stop(): Promise<void> {
        return Promise.resolve()
    }

    async flush(): Promise<void> {
        if (this.queuedRows.length === 0) {
            return
        }
        const rows = this.queuedRows
        this.queuedRows = []
        messageAssetsPendingRows.set(0)

        try {
            await Promise.all(
                rows.map((row) =>
                    this.outputs.produce(MESSAGE_ASSETS_OUTPUT, {
                        key: Buffer.from(row.invocation_id),
                        value: Buffer.from(safeClickhouseString(JSON.stringify(row))),
                    })
                )
            )
            const capturedByKind = new Map<MessageAssetRow['kind'], number>()
            for (const row of rows) {
                capturedByKind.set(row.kind, (capturedByKind.get(row.kind) ?? 0) + 1)
            }
            for (const [kind, count] of capturedByKind) {
                counterMessageAssetsCaptured.inc({ kind }, count)
            }
        } catch (error) {
            counterMessageAssetsFailed.inc(rows.length)
            logger.error('⚠️', `failed to flush message assets — dropping batch: ${error}`, {
                error: String(error),
                dropped: rows.length,
                rows: rows.map((r) => ({
                    team_id: r.team_id,
                    function_id: r.function_id,
                    invocation_id: r.invocation_id,
                    action_id: r.action_id,
                    person_id: r.person_id,
                    recipient: r.recipient,
                    sent_at: r.sent_at,
                })),
            })
            captureException(error)
        }
    }
}
