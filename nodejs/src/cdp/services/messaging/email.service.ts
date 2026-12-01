import { DateTime } from 'luxon'
import { SendMailOptions } from 'nodemailer'
import * as mimeFuncs from 'nodemailer/lib/mime-funcs'
import { Counter, Histogram } from 'prom-client'

import { CyclotronInvocationQueueParametersEmailType, EmailAttachmentMetadata } from '~/cdp/schema/cyclotron'
import { HogFlowEmailSendingRateLimit, HogFlowEmailSendingRateLimitSchema } from '~/cdp/schema/hogflow'
import {
    CyclotronJobInvocation,
    CyclotronJobInvocationHogFunction,
    CyclotronJobInvocationResult,
    HogFunctionType,
    IntegrationType,
    MessageAssetRow,
    MinimalAppMetric,
    isEmailQueue,
} from '~/cdp/types'
import { createAddLogFunction, logEntry } from '~/cdp/utils'
import { createInvocationResult } from '~/cdp/utils/invocation-utils'
import { buildIntegerMatcher } from '~/common/config/matchers'
import { logger } from '~/common/utils/logger'
import type { ValueMatcher } from '~/types'

import { TRANSACTIONAL_EMAIL_EVENT, isClickTrackingEnabled, isSensitiveMessage } from '../hogflows/hogflow-sensitivity'
import { IntegrationManagerService } from '../managers/integration-manager.service'
import { RecipientManagerRecipient, RecipientsManagerService } from '../managers/recipients-manager.service'
import { TeamWorkflowsConfigService } from '../managers/team-workflows-config.service'
import { WorkflowsActivationReporter } from '../monitoring/workflows-activation-reporter'
import { RateLimiterService } from '../rate-limiter/rate-limiter.service'
import {
    AttachmentMissingError,
    AttachmentStore,
    AttachmentStoreUnavailableError,
    LoadedAttachment,
} from './attachment-store'
import { getEmailQueuePriorityClass } from './email-priority'
import { selectEmailSenderIntegrationId } from './email-sender-selection'
import {
    EmailSkipReason,
    EmailStatusReason,
    EmailStatusService,
    isKeyedMessageId,
    isTransactionalEmailSend,
    messageCreatedAtOf,
} from './email-status.service'
import { EmailSuppressionService, SuppressionCheckOptions, SuppressionLookupError } from './email-suppression.service'
import {
    addTrackingToEmail,
    resolveEmailSendingAppSourceVersion,
    resolveEmailTrackingDistinctId,
} from './email-tracking.service'
import { UtmTagging, htmlForSes, tagEmailLinks, utmTagsFor } from './helpers/email-html'
import { plainTextFromHtml } from './helpers/email-text'
import { escapeHtml } from './helpers/escape-html'
import { mailDevTransport, mailDevWebUrl } from './helpers/maildev'
import { SES_EMAIL_STATUS_TAG, SES_SENSITIVE_TAG } from './helpers/ses'
import {
    parseAddressList as parseMailboxList,
    quoteMailbox,
    removeSuppressedRecipients,
    unquoteMailbox,
} from './helpers/suppressed-recipients'
import {
    EmailTrackingCodeSigner,
    MESSAGE_CREATED_HEADER_NAME,
    TRACKING_CODE_HEADER_NAME,
} from './helpers/tracking-code'
import { transactionalEmailIdentity, transactionalEmailIdentityTags } from './helpers/transactional-email-identity'
import { WorkflowRunTag } from './helpers/utm'
import { parseWorkflowEmailPause } from './helpers/workflow-email-pause'
import {
    AttachmentsNotAdmittedError,
    callsSettledBefore,
    declaredFileBytes,
    exceedsLargestSend,
    requireAdmission,
    settledBeforeAbort,
} from './in-flight-registry'
import { MessageAssetsService } from './message-assets.service'
import { MESSAGE_MAX_BYTES, estimateMessageBytes } from './message-estimate'
import {
    PreferencesTokenSource,
    RecipientTokensService,
    preferencesTokenSourceForInvocation,
} from './recipient-tokens.service'
import {
    MessageHeader,
    SesEmail,
    SesSendOutcomeKind,
    SesSendOutcomeOf,
    SesThrottleErrorName,
    SesTransport,
} from './ses-transport'

const emailEngagementSettingReadFailuresTotal = new Counter({
    name: 'cdp_email_engagement_setting_read_failures_total',
    help: 'Email sends whose engagement setting read failed after the send attempt. The send keeps its outcome.',
})

const AUTO_SUBMITTED_HEADER_NAME = 'Auto-Submitted'
const AUTO_SUBMITTED_HEADER_VALUE = 'auto-generated'
const AUTO_SUBMITTED_HEADER: MessageHeader = { Name: AUTO_SUBMITTED_HEADER_NAME, Value: AUTO_SUBMITTED_HEADER_VALUE }
const SES_HEADER_VALUE_MAX_LENGTH = 870
const UNSUBSCRIBE_URL_PLACEHOLDER = /\{\{\s*unsubscribe_url\s*\}\}/g

export function threadHeaders(thread: CyclotronInvocationQueueParametersEmailType['thread']): MessageHeader[] {
    if (!thread) {
        return []
    }
    const ids = [...thread.references.filter((id) => id !== thread.inReplyTo), thread.inReplyTo]
    const [root, ...rest] = ids
    const newest: string[] = []
    let length = root.length
    for (const id of rest.reverse()) {
        if (length + 1 + id.length > SES_HEADER_VALUE_MAX_LENGTH) {
            break
        }
        length += 1 + id.length
        newest.unshift(id)
    }
    return [
        { Name: 'In-Reply-To', Value: thread.inReplyTo },
        { Name: 'References', Value: [root, ...newest].join(' ') },
    ]
}

const emailSendsStoppedForJobOwnershipTotal = new Counter({
    name: 'cdp_email_sends_stopped_for_job_ownership_total',
    help: 'Emails a worker did not send right before the send, by reason: lost_job (a janitor reset gave the job to another worker, which sends it) or check_failed (the ownership read failed or did not answer in time, so the send waits for a retry).',
    labelNames: ['reason'],
})

const emailQueueToSendMs = new Histogram({
    name: 'cdp_email_queue_to_send_ms',
    help: 'Milliseconds an email waits on the email queue before its handoff to SES. For source="transactional_api" the wait starts when cdp-api created the job, or at its scheduled time for a scheduled send, so it is the time from the API\'s 202 or the scheduled time to SES and includes every throttled or rate-limited retry. For source="workflow" the wait starts at the job\'s scheduled time: when the job joined the email queue, or when a delayed or rescheduled send became due, so a retried send measures only its last wait. priority_class is the email queue lane. team_capped is true when the team sending cap delayed the send, so that alerts can leave out a wait that the cap causes on purpose. with_files is true for an email that carries attachment files, so plain sends can be read apart from them.',
    labelNames: ['source', 'priority_class', 'team_capped', 'with_files'],
    buckets: [100, 250, 500, 1_000, 2_500, 5_000, 10_000, 30_000, 60_000, 120_000, 300_000],
})

type EmailQueueWait = { source: 'transactional_api' | 'workflow'; startedAt: DateTime; teamCapped: boolean }

function transactionalWaitStart(invocation: CyclotronJobInvocationHogFunction): DateTime | undefined {
    const acceptedAt = invocation.state.acceptedAt
        ? DateTime.fromISO(invocation.state.acceptedAt, { zone: 'utc' })
        : undefined
    const start = acceptedAt?.isValid ? acceptedAt : invocation.queueCreatedAt
    const scheduledAt = invocation.state.scheduledAt ? DateTime.fromISO(invocation.state.scheduledAt) : undefined
    if (!start || !scheduledAt?.isValid) {
        return start
    }
    return DateTime.max(start, scheduledAt)
}

function emailQueueWait(invocation: CyclotronJobInvocationHogFunction): EmailQueueWait | undefined {
    const source =
        invocation.state.globals.event?.event === TRANSACTIONAL_EMAIL_EVENT ? 'transactional_api' : 'workflow'
    const startedAt = source === 'transactional_api' ? transactionalWaitStart(invocation) : invocation.queueDueAt
    return startedAt ? { source, startedAt, teamCapped: invocation.queueMetadata?.teamCapped === true } : undefined
}

export class SESThrottleError extends Error {
    public readonly errorCode: SesThrottleErrorName
    public readonly retryAfterMs: number

    constructor(errorCode: SesThrottleErrorName, retryAfterMs: number, message: string) {
        super(message)
        this.name = 'SESThrottleError'
        this.errorCode = errorCode
        this.retryAfterMs = retryAfterMs
    }
}

const EMAIL_ATTACHMENTS_MISSING = 'attachments_missing'
const EMAIL_ATTACHMENT_UNAVAILABLE = 'attachment_unavailable'
const EMAIL_MESSAGE_TOO_LARGE = 'message_too_large'
const MAX_ATTACHMENT_LOAD_RETRIES = 10
const MAX_OWNERSHIP_CHECK_RETRIES = 5
export const ATTACHMENT_SEND_DEADLINE_MS = 17_000
const OWNERSHIP_CHECK_TIMEOUT_MS = 5_000

class EmailSendDeadlineError extends Error {
    constructor(cause: unknown) {
        super('SES did not take the email before the send deadline', { cause })
        this.name = 'EmailSendDeadlineError'
    }
}

export type JobOwnershipCheck = (invocation: CyclotronJobInvocation) => Promise<boolean>

class MessageTooLargeError extends Error {
    constructor() {
        super('This email and its attachment files are larger than one email can carry')
        this.name = 'MessageTooLargeError'
    }
}

class SesNotReachedError extends Error {
    constructor(message: string) {
        super(`SES could not be reached (${message}), so the email was not sent`)
        this.name = 'SesNotReachedError'
    }
}

const isAttachmentLoadFailure = (error: unknown): boolean =>
    error instanceof AttachmentStoreUnavailableError ||
    error instanceof EmailSendDeadlineError ||
    error instanceof AttachmentsNotAdmittedError

const isRetryableBeforeSes = (error: unknown): boolean =>
    isAttachmentLoadFailure(error) || error instanceof SesNotReachedError

const withoutSendClaims = (metadata: CyclotronJobInvocationHogFunction['queueMetadata']): Record<string, any> => {
    const { teamBudgetClaimed: _teamBudget, workflowRateClaimed: _workflowRate, ...unclaimed } = metadata ?? {}
    return unclaimed
}

const attachmentLoadRetries = (invocation: CyclotronJobInvocationHogFunction): number =>
    invocation.queueMetadata?.attachmentLoadRetries ?? 0

function pickAttachmentLoadRetryDelayMs(retries: number): number {
    return Math.min(1_000 * retries + Math.floor(Math.random() * 1_000), 60_000)
}

function describeAttachmentFailure(
    error: unknown,
    tries: number
): { reason: EmailStatusReason; message: string } | null {
    if (error instanceof AttachmentMissingError) {
        return {
            reason: EMAIL_ATTACHMENTS_MISSING,
            message: `${EMAIL_ATTACHMENTS_MISSING}: the attachment files of this email are no longer stored, so it was not sent without them.`,
        }
    }
    if (error instanceof MessageTooLargeError) {
        return {
            reason: EMAIL_MESSAGE_TOO_LARGE,
            message: `${EMAIL_MESSAGE_TOO_LARGE}: this email and its attachment files are larger than one email can carry, so it was not sent.`,
        }
    }
    if (isAttachmentLoadFailure(error)) {
        return {
            reason: EMAIL_ATTACHMENT_UNAVAILABLE,
            message: `${EMAIL_ATTACHMENT_UNAVAILABLE}: the attachment files of this email could not be loaded, so it was not sent after ${tries} ${tries === 1 ? 'try' : 'tries'}.`,
        }
    }
    return null
}

class UnverifiedEmailDomainError extends Error {
    constructor() {
        super('The selected email integration domain is not verified')
        this.name = 'UnverifiedEmailDomainError'
    }
}

class SesSenderNotVerifiedError extends Error {}

class EmailSenderNotFoundError extends Error {}

const addressesIn = (text: string): string[] =>
    (text.match(/[^\s<>",;:]+@[^\s<>",;:]+/g) ?? []).map((address) => address.replace(/\.$/, '').toLowerCase())

function sesNamedSenderAsUnverified(refusal: SesSendOutcomeOf<'refused'>, senderEmail: string): boolean {
    return (
        refusal.errorName === 'MessageRejected' &&
        refusal.message.includes('not verified') &&
        addressesIn(refusal.message).includes(senderEmail.toLowerCase())
    )
}

function sentStatusReason(
    invocation: CyclotronJobInvocationHogFunction,
    trackingEnabled: boolean
): 'untracked' | 'clicks_untracked' | undefined {
    if (!trackingEnabled) {
        return 'untracked'
    }
    return isClickTrackingEnabled(invocation) ? undefined : 'clicks_untracked'
}

const isRealWorkflowSend = (invocation: CyclotronJobInvocationHogFunction, isTest: boolean): boolean =>
    !isTest && 'hogFlow' in invocation

const deliveredRecipients = (params: CyclotronInvocationQueueParametersEmailType): string[] => [
    unquoteMailbox(params.to.email),
    ...[...parseMailboxList(params.cc), ...parseMailboxList(params.bcc)].map(({ email }) => email),
]

function pickThrottleRetryDelayMs(): number {
    return 500 + Math.floor(Math.random() * 500)
}

const sesFailureMessage = (message: string): string => `Failed to send email via SES: ${message}`

function notSentError(outcome: SesSendOutcomeOf<'not_sent'>): Error {
    switch (outcome.reason) {
        case 'throttled':
            return new SESThrottleError(outcome.errorName, pickThrottleRetryDelayMs(), outcome.message)
        case 'before_deadline':
            return new EmailSendDeadlineError(outcome.cause)
        case 'before_connect':
            return new SesNotReachedError(outcome.message)
    }
}

type SesOutcomeHandlers = {
    [K in SesSendOutcomeKind]: (outcome: SesSendOutcomeOf<K>, senderEmail: string) => string
}

const SES_OUTCOMES: SesOutcomeHandlers = {
    accepted: (outcome) => outcome.messageId,
    not_sent: (outcome) => {
        throw notSentError(outcome)
    },
    refused: (outcome, senderEmail) => {
        throw sesNamedSenderAsUnverified(outcome, senderEmail)
            ? new SesSenderNotVerifiedError(sesFailureMessage(outcome.message))
            : new Error(sesFailureMessage(outcome.message))
    },
    unknown: (outcome) => {
        throw new Error(sesFailureMessage(outcome.message))
    },
}

function messageIdOrSendError<K extends SesSendOutcomeKind>(outcome: SesSendOutcomeOf<K>, senderEmail: string): string {
    return SES_OUTCOMES[outcome.kind](outcome, senderEmail)
}

function sendingProviderOf(integration: IntegrationType): 'ses' | 'maildev' {
    const provider = integration.config.provider ?? 'ses'
    if (provider === 'unsupported') {
        throw new Error('Email delivery mode not supported')
    }
    if (provider !== 'ses' && provider !== 'maildev') {
        throw new Error(
            "The sender's email provider is not recognized. Select a different sender in the workflow's email step."
        )
    }
    return provider
}

const workflowEmailRateLimitedTotal = new Counter({
    name: 'cdp_workflow_email_rate_limited_total',
    help: 'Email sends delayed by a user-configured per-workflow sending rate limit.',
})

function parseWorkflowEmailRateLimit(metadata: HogFunctionType['metadata']): HogFlowEmailSendingRateLimit | null {
    const raw = metadata?.email_sending_rate_limit
    if (!raw) {
        return null
    }
    const parsed = HogFlowEmailSendingRateLimitSchema.safeParse(raw)
    return parsed.success ? parsed.data : null
}

const workflowEmailPausedTotal = new Counter({
    name: 'cdp_workflow_email_paused_total',
    help: 'Email sends skipped because the workflow they belong to had its email paused for complaints or hard bounces.',
})

function pickTokenBucketRetryDelayMs(refillPerSecond: number): number {
    const tokenIntervalMs = 1000 / refillPerSecond
    const baseMs = Math.min(Math.max(tokenIntervalMs, 1_000), 5 * 60 * 1_000)
    return Math.floor(baseMs * (1 + Math.random()))
}

const CAP_RETRY_MIN_MS = 1_000
const CAP_RETRY_MAX_MS = 60 * 60 * 1_000

const SUPPRESSION_RETRY_MS = 30_000

function suppressionRetryDelayMs(attempt: number): number {
    return Math.min(Math.floor(SUPPRESSION_RETRY_MS * 2 ** (attempt - 1) * (1 + Math.random())), CAP_RETRY_MAX_MS)
}

const emailReservedParkMs = new Histogram({
    name: 'cdp_email_reserved_park_ms',
    help: 'How far into the future a rate-limit-denied email parked, by limiter.',
    labelNames: ['limiter'],
    buckets: [1_000, 5_000, 15_000, 60_000, 300_000, 900_000, 1_800_000, 3_600_000],
})

function pickReservedRetryDelayMs(retryAfterMs: number | null, refillPerSecond: number, reserved: boolean): number {
    if (retryAfterMs === null) {
        return pickTokenBucketRetryDelayMs(refillPerSecond)
    }
    if (reserved) {
        return retryAfterMs
    }
    const parkMs = Math.max(retryAfterMs, CAP_RETRY_MIN_MS)
    return Math.floor(parkMs * (1 + Math.random()))
}

const SENDING_LIMIT_LONG_DELAY_MS = 60 * 60 * 1_000

function sendStepOf(invocation: CyclotronJobInvocationHogFunction): string {
    return invocation.state.actionId
        ? `${invocation.state.actionId}:${invocation.state.actionStepCount ?? 0}`
        : invocation.id
}

function sendingLimitHoldStartMs(invocation: CyclotronJobInvocationHogFunction): number | null {
    const stamp = invocation.queueMetadata?.teamCappedAt
    if (typeof stamp !== 'string') {
        return null
    }
    const separator = stamp.lastIndexOf('@')
    if (separator < 0 || stamp.slice(0, separator) !== sendStepOf(invocation)) {
        return null
    }
    const heldAtMs = DateTime.fromISO(stamp.slice(separator + 1), { zone: 'utc' }).toMillis()
    return Number.isFinite(heldAtMs) ? heldAtMs : null
}

function sentOverAnHourAfterFirstLimitHold(invocation: CyclotronJobInvocationHogFunction): boolean {
    const heldSinceMs = sendingLimitHoldStartMs(invocation)
    return heldSinceMs !== null && Date.now() - heldSinceMs > SENDING_LIMIT_LONG_DELAY_MS
}

function emailMetric(
    invocation: CyclotronJobInvocationHogFunction,
    metricName:
        | 'email_sent'
        | 'email_failed'
        | 'email_untracked'
        | 'email_sending_limit_delayed'
        | 'email_sending_limit_delayed_over_1h'
): MinimalAppMetric {
    const appSourceVersion = resolveEmailSendingAppSourceVersion(invocation)
    return {
        team_id: invocation.teamId,
        app_source_id: invocation.parentRunId ?? invocation.functionId,
        instance_id: invocation.state.actionId || invocation.id,
        metric_kind: 'email',
        metric_name: metricName,
        count: 1,
        ...(appSourceVersion ? { app_source_version: appSourceVersion } : {}),
    }
}

const teamEmailCapDelayedTotal = new Counter({
    name: 'cdp_team_email_cap_delayed_total',
    help: 'Workflow email sends delayed by the team trust-tier sending cap, or that would have been. `mode=shadow` and `mode=transactional` both mean the send went out anyway.',
    labelNames: ['tier', 'bucket', 'mode'],
})

export type TeamEmailCapMode = 'off' | 'shadow' | 'enforce'

export function parseTeamEmailCapMode(value: string | undefined): TeamEmailCapMode {
    const mode = (value ?? '').trim().toLowerCase()
    return mode === 'shadow' || mode === 'enforce' ? mode : 'off'
}

export function parseTierCaps(value: string | undefined): number[] {
    const parts = (value ?? '')
        .split(',')
        .map((part) => part.trim())
        .filter((part) => part.length > 0)
    const caps = parts.map((part) => Number(part))
    if (caps.length === 0 || caps.some((cap) => !Number.isInteger(cap) || cap <= 0)) {
        return []
    }
    return caps
}

const DEFAULT_TEAM_EMAIL_TIER_DAILY_CAPS = [100, 1000, 3000, 10000, 30000, 100000, 300000, 1000000]

const TEAM_EMAIL_DAY_BUCKET_TTL_SECONDS = 3 * 24 * 60 * 60

type TeamEmailCapBucket = {
    key: string
    capacity: number
    refillPerSecond: number
    ttlSeconds: number
    label: string
}

export function teamEmailCapBucket(teamId: number, dailyCap: number): TeamEmailCapBucket {
    return {
        key: `@posthog/team-email-rate-day/{${teamId}}`,
        capacity: dailyCap,
        refillPerSecond: dailyCap / 86400,
        ttlSeconds: TEAM_EMAIL_DAY_BUCKET_TTL_SECONDS,
        label: `${dailyCap.toLocaleString('en-US')} emails per day`,
    }
}

export interface EmailServiceConfig {
    sesAccessKeyId: string
    sesSecretAccessKey: string
    sesRegion: string
    sesEndpoint: string
    sesTrackedConfigurationSet: string
    sesUntrackedConfigurationSet: string
    teamEmailCapMode?: TeamEmailCapMode
    teamEmailTierDailyCaps?: number[]
    utmLinkScannerTeams?: string
    workflowRunLinkTagTeams?: string
    templateTagsTeams?: string
    textPartTeams?: string
    attachmentSendDeadlineMs?: number
    ownershipCheckTimeoutMs?: number
}

export function sanitizeEmailSubject(subject: string): string {
    return subject
        .replace(/[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]/g, '')
        .replace(/[\r\n]+/g, ' ')
        .trim()
}

export function extractEmailsFromAddressList(value: string | undefined): string[] {
    if (typeof value !== 'string' || value.trim().length === 0) {
        return []
    }
    return value
        .split(',')
        .map((raw) => {
            const trimmed = raw.trim()
            const bracketed = trimmed.match(/<([^>]+)>/)
            return (bracketed ? bracketed[1] : trimmed).trim()
        })
        .filter((addr) => addr.length > 0)
}

const FROM_OVERRIDE_EMAIL_REGEX = /^[^\s@"<>,;]+@[^\s@"<>,;]+\.[^\s@"<>,;]+$/
const MAX_FROM_OVERRIDE_EMAIL_LENGTH = 254

const PRINTABLE_ASCII = /^[\x20-\x7E]*$/
const RFC_2047_MAX_ENCODED_WORD_LENGTH = 75

function cleanDisplayName(name: string | undefined): string {
    return (name ?? '').replace(/[\x00-\x1F\x7F]/g, '').trim()
}

function encodeDisplayName(name: string): string {
    return PRINTABLE_ASCII.test(name)
        ? quoteDisplayName(name)
        : mimeFuncs.encodeWord(name, 'Q', RFC_2047_MAX_ENCODED_WORD_LENGTH)
}

function quoteDisplayName(name: string): string {
    return `"${name.replace(/[\\"]/g, '\\$&')}"`
}

export function formatMailbox(name: string | undefined, email: string): string {
    const displayName = cleanDisplayName(name)
    return displayName ? `${encodeDisplayName(displayName)} <${email}>` : email
}

function toNodemailerAddress(name: string | undefined, email: string): { name: string; address: string } {
    return { name: cleanDisplayName(name), address: email }
}

export function parseAddressList(value?: string): string[] | undefined {
    if (!value || !value.trim()) {
        return undefined
    }
    const result = value
        .split(',')
        .map((addr) => addr.trim())
        .filter((addr) => addr.length > 0)
    return result.length > 0 ? result : undefined
}

type TeamSendingBudget = {
    charged: boolean
    delay: { retryDelayMs: number; label: string | null } | null
}

type EmailSender = { email: string; name: string }

type EmailSendSkip = {
    kind: 'skip'
    logLevel: 'info' | 'warn' | 'error'
    reason: string
    metricName: 'email_suspended' | 'email_paused' | 'email_missing_recipient' | 'email_suppressed'
    statusReason: EmailSkipReason
    marksRunSkipped: boolean
    blockedSendReport: 'missing_recipient' | null
}

type EmailSendDecision =
    | {
          kind: 'proceed'
          integration: IntegrationType
          from: EmailSender
          params: CyclotronInvocationQueueParametersEmailType
          trackingEnabled: boolean
      }
    | EmailSendSkip
    | { kind: 'error'; error: unknown; from?: EmailSender }

export class EmailService {
    sesTransport: SesTransport | null

    private recipientTokensService: RecipientTokensService
    private workflowRunLinkTagTeams: ValueMatcher<number>
    private stillOwnsJob: JobOwnershipCheck = () => Promise.resolve(true)
    private templateTagsTeams: ValueMatcher<number>
    private textPartTeams: ValueMatcher<number>

    constructor(
        private sesConfig: EmailServiceConfig,
        private integrationManager: IntegrationManagerService,
        private teamWorkflowsConfigService: TeamWorkflowsConfigService,
        encryptionSaltKeys: string,
        private siteUrl: string,
        private trackingCodeSigner: EmailTrackingCodeSigner,
        private emailSuppressionService: EmailSuppressionService,
        private recipientsManager: RecipientsManagerService,
        private emailStatusService: EmailStatusService | null,
        private workflowsActivationReporter: Pick<WorkflowsActivationReporter, 'report' | 'reportEmailSent'>,
        private messageAssetsService?: MessageAssetsService,
        private workflowEmailRateLimiter: RateLimiterService | null = null,
        private teamEmailRateLimiter: RateLimiterService | null = null,
        private attachmentStore: AttachmentStore | null = null
    ) {
        this.sesTransport = this.sesConfig.sesRegion
            ? new SesTransport({
                  region: this.sesConfig.sesRegion,
                  endpoint: this.sesConfig.sesEndpoint || undefined,
              })
            : null
        this.recipientTokensService = new RecipientTokensService(encryptionSaltKeys, siteUrl)
        this.workflowRunLinkTagTeams = buildIntegerMatcher(this.sesConfig.workflowRunLinkTagTeams, true)
        this.templateTagsTeams = buildIntegerMatcher(this.sesConfig.templateTagsTeams, true)
        this.textPartTeams = buildIntegerMatcher(this.sesConfig.textPartTeams, true)
    }

    private textPart(params: CyclotronInvocationQueueParametersEmailType, teamId: number): string {
        if (params.text || !params.html || !this.textPartTeams(teamId)) {
            return params.text ?? ''
        }
        return plainTextFromHtml(params.html)
    }

    public checkJobOwnershipBeforeSend(stillOwnsJob: JobOwnershipCheck): void {
        this.stillOwnsJob = stillOwnsJob
    }

    private async jobOwnershipBeforeSend(
        invocation: CyclotronJobInvocation,
        deadline: AbortSignal
    ): Promise<'owner' | 'lost_job' | 'check_failed'> {
        try {
            const owns = await settledBeforeAbort(deadline, this.stillOwnsJob(invocation))
            return owns ? 'owner' : 'lost_job'
        } catch (error) {
            logger.warn('Could not check job ownership before an email send', {
                invocationId: invocation.id,
                error: String(error),
            })
            return 'check_failed'
        }
    }

    private utmTaggingFor(
        invocation: CyclotronJobInvocationHogFunction,
        addLog: ReturnType<typeof createAddLogFunction>
    ): UtmTagging | null {
        const tags = utmTagsFor(invocation, (key, message) =>
            addLog('warn', `Used the default ${key} because its value has an error: ${message}`)
        )
        return tags
            ? {
                  tags,
                  siteUrl: this.siteUrl,
                  fixedScanner: buildIntegerMatcher(this.sesConfig.utmLinkScannerTeams, true)(invocation.teamId),
              }
            : null
    }

    private async workflowRunTagFor(
        invocation: CyclotronJobInvocationHogFunction,
        trackingEnabled: boolean,
        isTest: boolean,
        senderEmail: string
    ): Promise<WorkflowRunTag | null> {
        if (!trackingEnabled || !isClickTrackingEnabled(invocation) || isTest || isSensitiveMessage(invocation)) {
            return null
        }
        if (!this.workflowRunLinkTagTeams(invocation.teamId)) {
            return null
        }
        const untagged = { runId: null, senderEmail, siteUrl: this.siteUrl }
        const runLinkTag: unknown = invocation.hogFunction.metadata?.run_link_tag_enabled
        if (runLinkTag !== undefined && runLinkTag !== true) {
            return untagged
        }
        try {
            const enabled = await this.teamWorkflowsConfigService.tagsEmailLinksWithWorkflowRun(invocation.teamId)
            return enabled ? { ...untagged, runId: invocation.id } : untagged
        } catch (error) {
            logger.warn('Workflow run link tag lookup failed - sending without the tag', {
                teamId: invocation.teamId,
                functionId: invocation.functionId,
                error: error instanceof Error ? error.message : String(error),
            })
            return untagged
        }
    }

    public async executeSendEmail(
        invocation: CyclotronJobInvocationHogFunction,
        isTest = false
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>> {
        if (invocation.queueParameters?.type !== 'email') {
            throw new Error('Invocation passed to sendEmail is not an email function')
        }

        const result = createInvocationResult<CyclotronJobInvocationHogFunction>(
            invocation,
            { queuePriority: invocation.queuePriority },
            {
                finished: true,
            }
        )
        const addLog = createAddLogFunction(result.logs)

        const queueWait = isEmailQueue(invocation.queue) && !isTest ? emailQueueWait(invocation) : undefined

        const params = invocation.queueParameters
        const integrationId = selectEmailSenderIntegrationId(invocation.id, params.from)
        const storedIntegration = await this.integrationManager.get(integrationId)

        let success: boolean = false
        let rescheduled: boolean = false
        let assetRow: MessageAssetRow | null = null
        let trackingEnabled = true
        let sendingDomain = ''
        let failureReason: EmailStatusReason = 'provider_error'
        let senderNotVerified = false
        let messageId: string | undefined
        let teamBudgetCharged = false

        try {
            const decision = await this.decideSend(invocation, params, storedIntegration, addLog)
            if (decision.kind === 'skip') {
                return this.applySkip(result, invocation, isTest, addLog, decision)
            }
            if (decision.from) {
                sendingDomain = decision.from.email.split('@').pop()?.toLowerCase() ?? ''
            }
            if (decision.kind === 'error') {
                throw decision.error
            }
            const { integration, from, params: deliverableParams } = decision
            trackingEnabled = decision.trackingEnabled

            const provider = sendingProviderOf(integration)

            const workflowRateLimit = parseWorkflowEmailRateLimit(invocation.hogFunction.metadata)
            const sendStep = sendStepOf(invocation)
            let workflowRateClaimed = invocation.queueMetadata?.workflowRateClaimed === sendStep
            if (workflowRateLimit && this.workflowEmailRateLimiter && !isTest && !workflowRateClaimed) {
                const periodSeconds = workflowRateLimit.period === 'minute' ? 60 : 3600
                const refillPerSecond = workflowRateLimit.count / periodSeconds
                const capacity = Math.max(1, Math.ceil(refillPerSecond))
                const claim = await this.workflowEmailRateLimiter.claimOrReserve(
                    {
                        key: `@posthog/workflow-email-rate/${invocation.teamId}/${invocation.functionId}`,
                        requested: 1,
                        capacity,
                        refillPerSecond,
                    },
                    CAP_RETRY_MAX_MS
                )
                if (claim.granted === 0) {
                    workflowEmailRateLimitedTotal.inc()
                    result.finished = false
                    result.parked = true
                    result.invocation.queueParameters = params
                    result.invocation.queueMetadata = invocation.queueMetadata
                    const retryDelayMs = pickReservedRetryDelayMs(claim.retryAfterMs, refillPerSecond, claim.reserved)
                    emailReservedParkMs.labels('workflow-email').observe(retryDelayMs)
                    result.invocation.queueScheduledAt = DateTime.utc().plus({ milliseconds: retryDelayMs })
                    addLog(
                        'info',
                        `Sending rate limit reached (${workflowRateLimit.count} emails per ${workflowRateLimit.period}); retrying this email in ${Math.round(retryDelayMs / 1000)}s`
                    )
                    return result
                }
                workflowRateClaimed = true
            }

            const capRecipients =
                1 +
                extractEmailsFromAddressList(deliverableParams.cc).length +
                extractEmailsFromAddressList(deliverableParams.bcc).length
            const teamBudget = await this.claimTeamSendingBudget(invocation, isTest, capRecipients)
            teamBudgetCharged = teamBudget.charged
            const capDelay = teamBudget.delay
            const limitHeldSinceMs = sendingLimitHoldStartMs(invocation)
            if (capDelay) {
                result.finished = false
                result.parked = true
                result.invocation.queueParameters = params
                result.invocation.queueMetadata = { ...invocation.queueMetadata, teamCapped: true }
                if (capDelay.label && limitHeldSinceMs === null) {
                    result.invocation.queueMetadata.teamCappedAt = `${sendStep}@${DateTime.utc().toISO()}`
                    result.metrics.push(emailMetric(invocation, 'email_sending_limit_delayed'))
                }
                result.invocation.queueScheduledAt = DateTime.utc().plus({ milliseconds: capDelay.retryDelayMs })
                const capRetrySeconds = Math.round(capDelay.retryDelayMs / 1000)
                addLog(
                    'info',
                    capDelay.label
                        ? `This project reached its email sending limit of ${capDelay.label}. Retrying this email in ${capRetrySeconds}s. The limit rises as the project builds a clean sending history.`
                        : `Could not check this project's email sending limit, so this email is waiting. Retrying in ${capRetrySeconds}s. No action is needed on your side.`
                )
                return result
            }

            const paramsWithReplyTo =
                parseAddressList(deliverableParams.replyTo) || !integration.config.reply_to
                    ? deliverableParams
                    : { ...deliverableParams, replyTo: integration.config.reply_to }

            const sendParams = paramsWithReplyTo.html
                ? {
                      ...paramsWithReplyTo,
                      html: tagEmailLinks(
                          paramsWithReplyTo.html,
                          this.utmTaggingFor(invocation, addLog),
                          await this.workflowRunTagFor(invocation, trackingEnabled, isTest, from.email)
                      ),
                  }
                : paramsWithReplyTo

            const sendDeadlineMs = this.sesConfig.attachmentSendDeadlineMs ?? ATTACHMENT_SEND_DEADLINE_MS
            const sendDeadlineAt = Date.now() + sendDeadlineMs
            const deadline = params.attachments?.length ? AbortSignal.timeout(sendDeadlineMs) : undefined
            const files = deadline ? await this.loadAttachments(invocation.teamId, params.attachments!, deadline) : []
            const ownershipCheckRetries: number = invocation.queueMetadata?.ownershipCheckRetries ?? 0
            const ownershipCheckTimeoutMs = this.sesConfig.ownershipCheckTimeoutMs ?? OWNERSHIP_CHECK_TIMEOUT_MS
            const halfTheSendTimeLeftMs = Math.max(0, Math.floor((sendDeadlineAt - Date.now()) / 2))
            const ownership = isTest
                ? 'owner'
                : await this.jobOwnershipBeforeSend(
                      invocation,
                      AbortSignal.timeout(
                          deadline ? Math.min(ownershipCheckTimeoutMs, halfTheSendTimeLeftMs) : ownershipCheckTimeoutMs
                      )
                  )
            const sendsAfterFailedChecks =
                ownership === 'check_failed' && ownershipCheckRetries >= MAX_OWNERSHIP_CHECK_RETRIES
            if (ownership !== 'owner' && !sendsAfterFailedChecks) {
                const retries = ownershipCheckRetries + 1
                emailSendsStoppedForJobOwnershipTotal.inc({ reason: ownership })
                logger.warn('Stopped an email send right before it because this worker may not hold its job', {
                    invocationId: invocation.id,
                    teamId: invocation.teamId,
                    reason: ownership,
                })
                result.finished = false
                result.invocation.queueParameters = params
                result.invocation.queueMetadata = {
                    ...invocation.queueMetadata,
                    ownershipCheckRetries: retries,
                    ...(teamBudgetCharged ? { teamBudgetClaimed: true } : {}),
                    ...(workflowRateClaimed ? { workflowRateClaimed: sendStep } : {}),
                }
                result.invocation.queueScheduledAt = DateTime.utc().plus({
                    milliseconds: pickAttachmentLoadRetryDelayMs(retries),
                })
                return result
            }

            if (provider === 'maildev') {
                await this.sendEmailWithMaildev(result, sendParams, from, trackingEnabled, isTest, files)
            } else {
                messageId = await this.sendEmailWithSES(
                    result,
                    sendParams,
                    from,
                    trackingEnabled,
                    isTest,
                    queueWait,
                    files,
                    deadline
                )
            }

            if (!isTest && this.messageAssetsService) {
                assetRow = this.messageAssetsService.buildRowForEmail(invocation, sendParams)
            }
            const viewEmailToken = assetRow ? ` [Email:${invocation.id}:${invocation.state.actionId ?? ''}]` : ''
            addLog('info', `Email sent to ${sendParams.to.email} from ${from.name} <${from.email}>${viewEmailToken}`)
            success = true
            result.emailSendResult = { status: 'accepted' }
            if (isRealWorkflowSend(invocation, isTest)) {
                void this.workflowsActivationReporter.reportEmailSent(
                    invocation.teamId,
                    invocation.functionId,
                    deliveredRecipients(sendParams)
                )
            }
        } catch (error) {
            if (error instanceof SESThrottleError) {
                rescheduled = true
                result.finished = false
                result.parked = true
                result.invocation.queueParameters = params
                result.invocation.queueMetadata = invocation.queueMetadata
                result.invocation.queueScheduledAt = DateTime.utc().plus({ milliseconds: error.retryAfterMs })
                addLog('warn', `SES rate-limited (${error.errorCode}); rescheduling email in ${error.retryAfterMs}ms`)
            } else if (
                isRetryableBeforeSes(error) &&
                !isTest &&
                attachmentLoadRetries(invocation) < MAX_ATTACHMENT_LOAD_RETRIES
            ) {
                const retries = attachmentLoadRetries(invocation) + 1
                const retryDelayMs = pickAttachmentLoadRetryDelayMs(retries)
                rescheduled = true
                result.finished = false
                result.invocation.queueParameters = params
                result.invocation.queueMetadata = isAttachmentLoadFailure(error)
                    ? {
                          ...invocation.queueMetadata,
                          attachmentLoadRetries: retries,
                          ...(teamBudgetCharged ? { teamBudgetClaimed: true } : {}),
                      }
                    : { ...withoutSendClaims(invocation.queueMetadata), attachmentLoadRetries: retries }
                result.invocation.queueScheduledAt = DateTime.utc().plus({ milliseconds: retryDelayMs })
                addLog(
                    'warn',
                    `${error.message}; retry ${retries} of ${MAX_ATTACHMENT_LOAD_RETRIES} in ${Math.round(retryDelayMs / 1000)}s`
                )
            } else if (error instanceof SuppressionLookupError && !isTest) {
                const attempt = (invocation.queueMetadata?.suppressionLookupAttempts ?? 0) + 1
                const retryAfterMs = suppressionRetryDelayMs(attempt)
                rescheduled = true
                result.finished = false
                result.invocation.queueParameters = params
                result.invocation.queueMetadata = { ...invocation.queueMetadata, suppressionLookupAttempts: attempt }
                result.invocation.queueScheduledAt = DateTime.utc().plus({ milliseconds: retryAfterMs })
                addLog(
                    'warn',
                    `Could not check the suppression list, so this email is waiting. Retrying in ${Math.round(retryAfterMs / 1000)}s. No action is needed on your side.`
                )
            } else {
                const attachmentFailure = describeAttachmentFailure(error, attachmentLoadRetries(invocation) + 1)
                if (attachmentFailure) {
                    failureReason = attachmentFailure.reason
                }
                const message = attachmentFailure?.message ?? error.message
                addLog('error', message)
                result.error = message
                result.emailSendResult = { status: 'failed', reason: message }
                result.finished = true
                senderNotVerified =
                    error instanceof UnverifiedEmailDomainError ||
                    error instanceof SesSenderNotVerifiedError ||
                    error instanceof EmailSenderNotFoundError
                if (error instanceof UnverifiedEmailDomainError && isRealWorkflowSend(invocation, isTest)) {
                    void this.workflowsActivationReporter.report(invocation.teamId, 'workflows send failed', {
                        reason: 'unverified_domain',
                        channel: 'email',
                        workflow_id: invocation.functionId,
                    })
                }
            }
        }

        if (rescheduled) {
            return result
        }

        result.invocation.state.vmState?.stack.push({
            success,
        })

        if (!isTest) {
            result.metrics.push({
                ...emailMetric(invocation, success ? 'email_sent' : 'email_failed'),
                prometheus_metric_name: senderNotVerified ? 'email_sender_unverified' : undefined,
            })

            if (success && !trackingEnabled) {
                result.metrics.push(emailMetric(invocation, 'email_untracked'))
            }

            if (success && sentOverAnHourAfterFirstLimitHold(invocation)) {
                result.metrics.push(emailMetric(invocation, 'email_sending_limit_delayed_over_1h'))
            }

            if (success && assetRow) {
                result.messageAssets.push(assetRow)
            }

            if (this.emailStatusService && isTransactionalEmailSend(invocation)) {
                this.emailStatusService.queue({
                    teamId: invocation.teamId,
                    messageId: invocation.id,
                    status: success ? 'sent' : 'failed',
                    reason: success ? sentStatusReason(invocation, trackingEnabled) : failureReason,
                    sendingDomain,
                    providerMessageId: messageId,
                    messageCreatedAt: messageCreatedAtOf(invocation.state.globals.event),
                })
            }
        }

        const distinctId = resolveEmailTrackingDistinctId(invocation)
        const workflowVersion = invocation.state.renderedWorkflowVersion
        if (distinctId && !isTest && (await this.readEngagementCaptureOrWarn(invocation, addLog))) {
            result.capturedPostHogEvents.push({
                team_id: invocation.teamId,
                timestamp: new Date().toISOString(),
                distinct_id: distinctId,
                event: success ? '$workflows_email_sent' : '$workflows_email_failed',
                properties: {
                    $workflow_id: invocation.functionId,
                    $workflow_action_id: invocation.state.actionId,
                    $workflow_invocation_id: invocation.id,
                    ...(workflowVersion !== undefined ? { $workflow_version: workflowVersion } : {}),
                    ...(messageId ? { $email_message_id: messageId } : {}),
                    ...(isTransactionalEmailSend(invocation)
                        ? {
                              $email_transactional: true,
                              ...transactionalEmailIdentity(params.template ?? invocation.hogFunction?.metadata),
                          }
                        : {}),
                    $email_to: params.to.email,
                    ...(isSensitiveMessage(invocation) ? {} : { $email_subject: params.subject }),
                    $email_tracking_enabled: trackingEnabled,
                    ...(params.attachments?.length
                        ? {
                              $email_attachment_count: params.attachments.length,
                              $email_attachment_bytes: params.attachments.reduce(
                                  (sum, file) => sum + file.sizeBytes,
                                  0
                              ),
                          }
                        : {}),
                },
            })
        }

        return result
    }

    private async decideSend(
        invocation: CyclotronJobInvocationHogFunction,
        params: CyclotronInvocationQueueParametersEmailType,
        integration: IntegrationType | null,
        addLog: ReturnType<typeof createAddLogFunction>
    ): Promise<EmailSendDecision> {
        let from: EmailSender | undefined
        try {
            const suspensionCause = await this.teamWorkflowsConfigService.getEmailSendingSuspension(invocation.teamId)
            if (suspensionCause) {
                logger.warn('Skipping email send for a suspended team', {
                    teamId: invocation.teamId,
                    cause: suspensionCause,
                })
                return {
                    kind: 'skip',
                    logLevel: 'warn',
                    reason:
                        suspensionCause === 'staff'
                            ? 'Skipping send: email sending is suspended for this project. Contact support to get sending re-enabled.'
                            : 'Skipping send: our email provider paused sending for this project. Check the Reputation tab to see what to fix.',
                    metricName: 'email_suspended',
                    statusReason: 'sending_suspended',
                    marksRunSkipped: false,
                    blockedSendReport: null,
                }
            }

            const workflowPause = parseWorkflowEmailPause(invocation.hogFunction.metadata)
            if (workflowPause) {
                workflowEmailPausedTotal.inc()
                const pauseDetail = workflowPause.reason ? ` ${workflowPause.reason}` : ''
                return {
                    kind: 'skip',
                    logLevel: 'error',
                    reason: workflowPause.byStaff
                        ? `Skipping send: PostHog staff paused email sending for this workflow.${pauseDetail} Contact support to get sending re-enabled.`
                        : `Skipping send: email sending is paused for this workflow.${pauseDetail} Resume it from the workflow page once the audience is cleaned up.`,
                    metricName: 'email_paused',
                    statusReason: 'sending_paused',
                    marksRunSkipped: true,
                    blockedSendReport: null,
                }
            }

            if (!integration || integration.team_id !== invocation.teamId) {
                throw new EmailSenderNotFoundError(
                    "Email integration not found. The sender configured for this step no longer exists — select a new sender in the workflow's email step."
                )
            }
            if (integration.kind !== 'email') {
                throw new Error(
                    "The integration configured for this step is not an email channel — select an email sender in the workflow's email step."
                )
            }

            from = this.resolveFromSender(integration, params.from, addLog)

            if (!params.to?.email?.trim()) {
                return {
                    kind: 'skip',
                    logLevel: 'warn',
                    reason: 'Skipping send: the recipient has no email address. Add a filter so only people with an email address reach this step.',
                    metricName: 'email_missing_recipient',
                    statusReason: 'missing_recipient',
                    marksRunSkipped: true,
                    blockedSendReport: 'missing_recipient',
                }
            }

            const recipients = this.withoutMarketingCopies(invocation, params, addLog)
            const suppressionOptions: SuppressionCheckOptions = {
                transactional: invocation.hogFunction?.metadata?.message_category_type === 'transactional',
            }
            const suppression = await removeSuppressedRecipients(recipients, (email) =>
                this.emailSuppressionService.isSuppressed(invocation.teamId, email, suppressionOptions)
            )
            if (suppression.skip) {
                return {
                    kind: 'skip',
                    logLevel: 'info',
                    reason: `Skipping send: ${suppression.removed.join(', ')} ${suppression.removed.length === 1 ? 'is' : 'are'} on the suppression list and no cc address can receive the email instead`,
                    metricName: 'email_suppressed',
                    statusReason: 'recipient_suppressed',
                    marksRunSkipped: false,
                    blockedSendReport: null,
                }
            }
            if (suppression.removed.length > 0) {
                const promoted = suppression.promotedTo
                    ? ` ${suppression.promotedTo.email} moves from cc to the To field.`
                    : ''
                addLog(
                    'warn',
                    `Not sending to ${suppression.removed.join(', ')} because ${suppression.removed.length === 1 ? 'it is' : 'they are'} on the suppression list.${promoted} The email still goes to the other recipients.`
                )
            }
            const deliverableParams = this.withUnsubscribeLink(invocation, {
                ...recipients,
                to:
                    suppression.promotedTo ??
                    (recipients.to?.email
                        ? { ...recipients.to, email: quoteMailbox(unquoteMailbox(recipients.to.email)) }
                        : recipients.to),
                cc: suppression.cc,
                bcc: suppression.bcc,
            })

            return {
                kind: 'proceed',
                integration,
                from,
                params: deliverableParams,
                trackingEnabled: await this.resolveTrackingEnabled(invocation, deliverableParams),
            }
        } catch (error) {
            return { kind: 'error', error, from }
        }
    }

    private applySkip(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>,
        invocation: CyclotronJobInvocationHogFunction,
        isTest: boolean,
        addLog: ReturnType<typeof createAddLogFunction>,
        skip: EmailSendSkip
    ): CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction> {
        addLog(skip.logLevel, skip.reason)
        result.emailSendResult = { status: 'skipped', reason: skip.reason }
        this.emailStatusService?.queueSkippedSend(invocation, skip.statusReason, isTest)
        if (!isTest) {
            result.metrics.push({
                team_id: invocation.teamId,
                app_source_id: invocation.parentRunId ?? invocation.functionId,
                instance_id: invocation.state.actionId || invocation.id,
                metric_kind: 'email',
                metric_name: skip.metricName,
                count: 1,
            })
        }
        if (skip.blockedSendReport && isRealWorkflowSend(invocation, isTest)) {
            void this.workflowsActivationReporter.report(invocation.teamId, 'workflows send blocked', {
                reason: skip.blockedSendReport,
                channel: 'email',
                workflow_id: invocation.functionId,
            })
        }
        if (skip.marksRunSkipped) {
            result.skipped = true
        }
        result.invocation.state.vmState?.stack.push({ success: false })
        return result
    }

    private async readEngagementCaptureOrWarn(
        invocation: CyclotronJobInvocationHogFunction,
        addLog: ReturnType<typeof createAddLogFunction>
    ): Promise<boolean> {
        try {
            return await this.teamWorkflowsConfigService.shouldCaptureEngagementEvents(invocation.teamId)
        } catch (error) {
            emailEngagementSettingReadFailuresTotal.inc()
            logger.error('Failed to read the email engagement capture setting', {
                teamId: invocation.teamId,
                functionId: invocation.functionId,
                actionId: invocation.state.actionId,
                invocationId: invocation.id,
                error: error instanceof Error ? error.message : String(error),
            })
            addLog('warn', 'Could not read the engagement setting, so no engagement event was recorded for this email.')
            return false
        }
    }

    private async claimTeamSendingBudget(
        invocation: CyclotronJobInvocationHogFunction,
        isTest: boolean,
        recipients: number = 1
    ): Promise<TeamSendingBudget> {
        if (invocation.queueMetadata?.teamBudgetClaimed === true) {
            return { charged: true, delay: null }
        }
        const mode: TeamEmailCapMode = this.sesConfig.teamEmailCapMode ?? 'off'
        if (mode === 'off' || isTest || !this.teamEmailRateLimiter) {
            return { charged: false, delay: null }
        }

        const teamTier = await this.teamWorkflowsConfigService.getEmailSendingTier(invocation.teamId)
        if (teamTier === null) {
            return { charged: false, delay: null }
        }

        const dailyCaps = this.sesConfig.teamEmailTierDailyCaps?.length
            ? this.sesConfig.teamEmailTierDailyCaps
            : DEFAULT_TEAM_EMAIL_TIER_DAILY_CAPS
        const tier = Math.min(Math.max(teamTier, 0), dailyCaps.length - 1)

        const bucket = teamEmailCapBucket(invocation.teamId, dailyCaps[tier])
        const requested = Math.min(Math.max(1, recipients), bucket.capacity)

        const isTransactional = invocation.hogFunction?.metadata?.message_category_type === 'transactional'

        if (mode === 'enforce' && !isTransactional) {
            const claim = await this.teamEmailRateLimiter.claimAllOrNothing({ ...bucket, requested }, CAP_RETRY_MAX_MS)
            if (claim.granted) {
                return { charged: true, delay: null }
            }
            const capReached = claim.retryAfterMs !== null
            teamEmailCapDelayedTotal.inc({
                tier: String(tier),
                bucket: capReached ? 'day' : 'limiter_unavailable',
                mode,
            })
            const retryDelayMs = pickReservedRetryDelayMs(claim.retryAfterMs, bucket.refillPerSecond, claim.reserved)
            emailReservedParkMs.labels('team-email').observe(retryDelayMs)
            return { charged: false, delay: { retryDelayMs, label: capReached ? bucket.label : null } }
        }

        const observedMode = isTransactional ? 'transactional' : mode
        const granted = await this.teamEmailRateLimiter.claimUpTo({ ...bucket, requested })
        if (granted < requested) {
            teamEmailCapDelayedTotal.inc({ tier: String(tier), bucket: 'day', mode: observedMode })
            logger.info(
                '📧',
                isTransactional
                    ? 'Transactional email sent past the team sending cap'
                    : 'Team email sending cap would have delayed this send',
                {
                    teamId: invocation.teamId,
                    tier,
                    bucket: 'day',
                    cap: bucket.label,
                }
            )
        }
        return { charged: true, delay: null }
    }

    private async resolveTrackingEnabled(
        invocation: CyclotronJobInvocationHogFunction,
        params: CyclotronInvocationQueueParametersEmailType
    ): Promise<boolean> {
        if (
            invocation.hogFunction?.metadata?.tracking_enabled === false ||
            invocation.state?.send?.tracking.opens === false
        ) {
            return false
        }
        if (invocation.hogFunction?.metadata?.message_category_type === 'transactional') {
            return true
        }

        try {
            const consentMode = await this.teamWorkflowsConfigService.getEmailTrackingConsentMode(invocation.teamId)
            if (consentMode === 'off') {
                return true
            }

            const recipients: string[] = []
            if (params.to?.email && params.to.email.trim()) {
                recipients.push(unquoteMailbox(params.to.email))
            }
            recipients.push(...extractEmailsFromAddressList(params.cc).map(unquoteMailbox))
            recipients.push(...extractEmailsFromAddressList(params.bcc).map(unquoteMailbox))

            const consents = await Promise.all(
                recipients.map(async (email) => {
                    const recipient = await this.recipientsManager.get({
                        teamId: invocation.teamId,
                        identifier: email,
                        anyCase: true,
                    })
                    return recipient ? this.recipientsManager.getEmailTrackingPreference(recipient) : 'NO_PREFERENCE'
                })
            )
            return consents.every((consent) =>
                consentMode === 'opt_in' ? consent === 'OPTED_IN' : consent !== 'OPTED_OUT'
            )
        } catch (error) {
            logger.warn('Email tracking consent lookup failed - sending untracked', {
                teamId: invocation.teamId,
                functionId: invocation.functionId,
                error: error instanceof Error ? error.message : String(error),
            })
            return false
        }
    }

    private resolveFromSender(
        integration: IntegrationType,
        from: CyclotronInvocationQueueParametersEmailType['from'],
        addLog: ReturnType<typeof createAddLogFunction>
    ): { email: string; name: string } {
        if (!integration.config.verified) {
            throw new UnverifiedEmailDomainError()
        }

        if (!integration.config.email || !integration.config.name) {
            throw new Error('The selected email integration is not configured correctly')
        }

        const overrideName = cleanDisplayName(from.name)

        return {
            email: this.resolveFromEmailAddress(integration, from.email?.trim(), addLog),
            name: overrideName || integration.config.name,
        }
    }

    private resolveFromEmailAddress(
        integration: IntegrationType,
        overrideEmail: string | undefined,
        addLog: ReturnType<typeof createAddLogFunction>
    ): string {
        if (!overrideEmail) {
            return integration.config.email
        }

        if (overrideEmail.length > MAX_FROM_OVERRIDE_EMAIL_LENGTH) {
            addLog(
                'warn',
                `Ignoring the custom sender address because it is too long. Sending from ${integration.config.email} instead. Use a From address with ${MAX_FROM_OVERRIDE_EMAIL_LENGTH} characters or fewer.`
            )
            return integration.config.email
        }

        if (!FROM_OVERRIDE_EMAIL_REGEX.test(overrideEmail)) {
            addLog(
                'warn',
                `Ignoring the custom sender address "${overrideEmail}": it is not a valid email address. Sending from ${integration.config.email} instead. Fix the From address in the workflow's email step so it resolves to a single valid address.`
            )
            return integration.config.email
        }

        const integrationDomain: string = (
            integration.config.domain ??
            integration.config.email.split('@')[1] ??
            ''
        ).toLowerCase()
        const overrideDomain = overrideEmail.split('@')[1].toLowerCase()
        if (!integrationDomain || overrideDomain !== integrationDomain) {
            addLog(
                'warn',
                `Ignoring the custom sender address "${overrideEmail}": it is not on the verified domain "${integrationDomain}" of the selected sender. Sending from ${integration.config.email} instead. Use an address on that domain, or select a different sender in the workflow's email step.`
            )
            return integration.config.email
        }

        return overrideEmail
    }

    private async loadAttachments(
        teamId: number,
        files: EmailAttachmentMetadata[],
        deadline: AbortSignal
    ): Promise<LoadedAttachment[]> {
        if (exceedsLargestSend(declaredFileBytes(files))) {
            throw new MessageTooLargeError()
        }
        const admission = requireAdmission(files)
        if (!this.attachmentStore) {
            throw new AttachmentStoreUnavailableError(new Error('No attachment store is configured on this pod'))
        }
        await callsSettledBefore(deadline).catch((reason) => {
            throw new AttachmentStoreUnavailableError(reason)
        })
        const loadFailed = new AbortController()
        try {
            return await this.attachmentStore.load(teamId, admission, AbortSignal.any([deadline, loadFailed.signal]))
        } catch (error) {
            loadFailed.abort(error)
            throw error
        }
    }

    private async sendEmailWithMaildev(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>,
        params: CyclotronInvocationQueueParametersEmailType,
        from: { email: string; name: string },
        trackingEnabled: boolean,
        isTest = false,
        files: LoadedAttachment[] = []
    ): Promise<void> {
        const text = this.textPart(params, result.invocation.teamId)
        const mailOptions: SendMailOptions = {
            from: toNodemailerAddress(from.name, from.email),
            to: toNodemailerAddress(params.to.name, params.to.email),
            subject: sanitizeEmailSubject(params.subject),
            ...(text ? { text } : {}),
            headers: Object.fromEntries(
                [AUTO_SUBMITTED_HEADER, ...threadHeaders(params.thread)].map(({ Name, Value }) => [Name!, Value!])
            ),
            ...(params.html
                ? {
                      html: trackingEnabled
                          ? addTrackingToEmail(params.html, result.invocation, this.trackingCodeSigner, isTest)
                          : params.html,
                  }
                : {}),
        }

        const ccAddresses = parseAddressList(params.cc)
        const bccAddresses = parseAddressList(params.bcc)
        const replyToAddresses = parseAddressList(params.replyTo)

        if (ccAddresses) {
            mailOptions.cc = ccAddresses
        }
        if (bccAddresses) {
            mailOptions.bcc = bccAddresses
        }
        if (replyToAddresses) {
            mailOptions.replyTo = replyToAddresses
        }
        if (files.length) {
            mailOptions.attachments = files.map(({ file, bytes }) => ({
                filename: file.filename,
                content: Buffer.from(bytes),
                contentType: file.contentType,
                cid: file.contentId,
                contentDisposition: file.contentId ? 'inline' : 'attachment',
            }))
        }

        const response = await mailDevTransport!.sendMail(mailOptions)

        if (!response.accepted) {
            throw new Error(`Failed to send email to maildev: ${JSON.stringify(response)}`)
        }

        result.logs.push(logEntry('debug', `Email sent to your local maildev server: ${mailDevWebUrl}`))
    }

    private async sendEmailWithSES(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>,
        params: CyclotronInvocationQueueParametersEmailType,
        from: { email: string; name: string },
        trackingEnabled: boolean,
        isTest = false,
        queueWait?: EmailQueueWait,
        files: LoadedAttachment[] = [],
        deadline?: AbortSignal
    ): Promise<string> {
        if (!this.sesTransport) {
            throw new Error('SES is not configured - set SES_REGION and AWS credentials')
        }
        if (!trackingEnabled && !this.sesConfig.sesUntrackedConfigurationSet) {
            throw new Error(
                'Email not sent: tracking is off, but SES_UNTRACKED_CONFIGURATION_SET is empty. Set it to the SES configuration set without open and click tracking.'
            )
        }
        const distinctId = resolveEmailTrackingDistinctId(result.invocation)
        const workflowVersion = result.invocation.state.renderedWorkflowVersion
        const trackingCode = this.trackingCodeSigner.generate(
            { ...result.invocation, distinctId, workflowVersion },
            isTest
        )
        const messageCreatedAt = isKeyedMessageId(result.invocation.id)
            ? messageCreatedAtOf(result.invocation.state.globals.event)
            : undefined
        const shortTrackingCode = this.trackingCodeSigner.generateShort(result.invocation)

        const html = params.html
            ? htmlForSes(
                  params.html,
                  trackingEnabled ? { invocation: result.invocation, signer: this.trackingCodeSigner, isTest } : null,
                  params.preheader
              )
            : null
        const fitsInMessage = (text: string): boolean =>
            estimateMessageBytes(
                files.map(({ bytes }) => bytes.byteLength),
                [html ?? '', text],
                sanitizeEmailSubject(params.subject)
            ) <= MESSAGE_MAX_BYTES
        if (files.length > 0 && !fitsInMessage(params.text ?? '')) {
            throw new MessageTooLargeError()
        }
        const candidateText = this.textPart(params, result.invocation.teamId)
        const text = candidateText === (params.text ?? '') || fitsInMessage(candidateText) ? candidateText : ''
        const htmlBody = html ? { Html: { Data: html, Charset: 'UTF-8' } } : {}

        const sendEmailParams: SesEmail = {
            FromEmailAddress: formatMailbox(from.name, from.email),
            Destination: {
                ToAddresses: [formatMailbox(params.to.name, params.to.email)],
            },
            Content: {
                Simple: {
                    Subject: {
                        Data: sanitizeEmailSubject(params.subject),
                        Charset: 'UTF-8',
                    },
                    Body: {
                        ...(text ? { Text: { Data: text, Charset: 'UTF-8' } } : {}),
                        ...htmlBody,
                    },
                },
            },
            ConfigurationSetName: trackingEnabled
                ? this.sesConfig.sesTrackedConfigurationSet
                : this.sesConfig.sesUntrackedConfigurationSet,
            EmailTags: [
                { Name: 'ph_id', Value: shortTrackingCode },
                ...(isSensitiveMessage(result.invocation) ? [{ Name: SES_SENSITIVE_TAG, Value: 'true' }] : []),
                ...(!isTest && isTransactionalEmailSend(result.invocation)
                    ? [
                          { Name: SES_EMAIL_STATUS_TAG, Value: 'true' },
                          ...(this.templateTagsTeams(result.invocation.teamId)
                              ? transactionalEmailIdentityTags(
                                    params.template ?? result.invocation.hogFunction?.metadata
                                )
                              : []),
                      ]
                    : []),
            ],
            FeedbackForwardingEmailAddress: from.email,
        }

        sendEmailParams.TenantName = `team-${result.invocation.teamId}`

        const trackingHeader: MessageHeader = { Name: TRACKING_CODE_HEADER_NAME, Value: trackingCode }
        const messageCreatedHeaders: MessageHeader[] = messageCreatedAt
            ? [
                  {
                      Name: MESSAGE_CREATED_HEADER_NAME,
                      Value: this.trackingCodeSigner.messageCreatedHeaderValue(
                          result.invocation.id,
                          messageCreatedAt.getTime()
                      ),
                  },
              ]
            : []

        const isTransactionalEmail = result.invocation.hogFunction?.metadata?.message_category_type === 'transactional'
        if (sendEmailParams.Content?.Simple) {
            const unsubscribeHeaders = !isTransactionalEmail
                ? this.generateUnsubscribeHeaders(
                      { team_id: result.invocation.teamId, identifier: unquoteMailbox(params.to.email) },
                      preferencesTokenSourceForInvocation(result.invocation)
                  )
                : []
            sendEmailParams.Content.Simple.Headers = [
                ...unsubscribeHeaders,
                trackingHeader,
                ...messageCreatedHeaders,
                AUTO_SUBMITTED_HEADER,
                ...threadHeaders(params.thread),
            ]
        }

        const replyToAddresses = parseAddressList(params.replyTo)
        const ccAddresses = parseAddressList(params.cc)
        const bccAddresses = parseAddressList(params.bcc)

        if (replyToAddresses) {
            sendEmailParams.ReplyToAddresses = replyToAddresses
        }
        if (ccAddresses) {
            sendEmailParams.Destination!.CcAddresses = ccAddresses
        }
        if (bccAddresses) {
            sendEmailParams.Destination!.BccAddresses = bccAddresses
        }

        const withFiles = files.length > 0 ? 'true' : 'false'
        if (queueWait) {
            emailQueueToSendMs
                .labels({
                    source: queueWait.source,
                    priority_class: getEmailQueuePriorityClass(result.invocation.hogFunction.metadata),
                    team_capped: queueWait.teamCapped ? 'true' : 'false',
                    with_files: withFiles,
                })
                .observe(Math.max(0, Date.now() - queueWait.startedAt.toMillis()))
        }

        const outcome = await this.sesTransport.send(
            deadline ? { email: sendEmailParams, files, deadline } : { email: sendEmailParams }
        )
        return messageIdOrSendError(outcome, from.email)
    }

    private withoutMarketingCopies(
        invocation: CyclotronJobInvocationHogFunction,
        params: CyclotronInvocationQueueParametersEmailType,
        addLog: ReturnType<typeof createAddLogFunction>
    ): CyclotronInvocationQueueParametersEmailType {
        if (invocation.state?.send?.category?.type !== 'marketing') {
            return params
        }
        if (params.cc?.trim() || params.bcc?.trim()) {
            addLog(
                'warn',
                "Not sending this email's copies: a marketing email goes only to its recipient, with their own unsubscribe link."
            )
        }
        return { ...params, cc: undefined, bcc: undefined }
    }

    private withUnsubscribeLink(
        invocation: CyclotronJobInvocationHogFunction,
        params: CyclotronInvocationQueueParametersEmailType
    ): CyclotronInvocationQueueParametersEmailType {
        if (invocation.state?.send?.category?.type !== 'marketing' || !params.to?.email) {
            return params
        }
        const url = this.recipientTokensService.generatePreferencesUrl(
            { team_id: invocation.teamId, identifier: unquoteMailbox(params.to.email) },
            preferencesTokenSourceForInvocation(invocation)
        )
        const expandedBytes = (body: string | undefined, link: string): number =>
            (body?.match(UNSUBSCRIBE_URL_PLACEHOLDER) ?? []).reduce(
                (total, placeholder) => total + Buffer.byteLength(link) - placeholder.length,
                Buffer.byteLength(body ?? '')
            )
        if (exceedsLargestSend(expandedBytes(params.html, escapeHtml(url)) + expandedBytes(params.text, url))) {
            throw new MessageTooLargeError()
        }
        return {
            ...params,
            html: params.html.replace(UNSUBSCRIBE_URL_PLACEHOLDER, () => escapeHtml(url)),
            text: params.text?.replace(UNSUBSCRIBE_URL_PLACEHOLDER, () => url),
        }
    }

    private generateUnsubscribeHeaders(
        recipient: Pick<RecipientManagerRecipient, 'team_id' | 'identifier'>,
        source: PreferencesTokenSource | undefined
    ): MessageHeader[] {
        const listUnsubscribe = (tokenSource: PreferencesTokenSource | undefined): string =>
            `<${this.recipientTokensService.generateOneClickUnsubscribeUrl(recipient, tokenSource)}>`
        let listUnsubscribeValue = listUnsubscribe(source)
        if (source && listUnsubscribeValue.length > SES_HEADER_VALUE_MAX_LENGTH) {
            listUnsubscribeValue = listUnsubscribe({ appSourceId: source.appSourceId, instanceId: source.instanceId })
        }
        return [
            {
                Name: 'List-Unsubscribe',
                Value: listUnsubscribeValue,
            },
            {
                Name: 'List-Unsubscribe-Post',
                Value: 'List-Unsubscribe=One-Click',
            },
        ]
    }
}
