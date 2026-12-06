import express from 'ultimate-express'
import { z } from 'zod'

import { ModifiedRequest } from '~/common/api/router'
import { buildIntegerMatcher } from '~/common/config/matchers'
import type { RedisV2 } from '~/common/redis/redis-v2'
import { logger } from '~/common/utils/logger'
import type { ValueMatcher } from '~/types'

import { PluginsServerConfig } from '../types'
import { CdpOutputs } from './cdp-services'
import { CdpConsumerBaseDeps } from './consumers/cdp-base.consumer'
import { IntakeProducer, intakeClusterOf } from './intake/intake-producer'
import { RunIntake } from './intake/run-intake'
import type { CyclotronV2JobProducer } from './services/cyclotron-v2'
import { filesWorkflowShape } from './services/hogflows/files-workflow-shape'
import { HogFlowFunctionsService } from './services/hogflows/hogflow-functions.service'
import { HogFlowManagerService } from './services/hogflows/hogflow-manager.service'
import {
    ATTACHMENT_UPLOAD_TOKEN_CLAIMS,
    AcceptedSendRequestSchema,
    CODE_SEND_TOKEN_CLAIMS,
    RescheduleRequestSchema,
    TEMPLATE_SEND_TOKEN_CLAIMS,
    TransactionalEmailOutcome,
    TransactionalEmailRequest,
    TransactionalEmailRequestSchema,
    TransactionalEmailStageTimer,
    TransactionalSendRefusal,
    isRecipientFormatIssue,
    transactionalEmailRequestsTotal,
} from './services/hogflows/transactional-email'
import {
    BATCH_PUBLISH_DEADLINE_MS,
    BatchCapacity,
    BatchSlotRequestSchema,
    CODE_SEND_BATCH_TOKEN_CLAIMS,
    CodeSendBatchRequestSchema,
    TEMPLATE_BATCH_TOKEN_CLAIMS,
    TemplateBatchRequestSchema,
    TransactionalEmailBatchRequest,
    exceedsCopyLimits,
    slotRequestOf,
    transactionalEmailBatchRequestsTotal,
} from './services/hogflows/transactional-email-batch'
import { TransactionalEmailBodySizing } from './services/hogflows/transactional-email-body-sizing'
import {
    KeyedTransactionalEmailRequest,
    ScheduledTransactionalSends,
    TransactionalSendResult,
    TransactionalSends,
    transactionalEmailRunId,
} from './services/hogflows/transactional-sends'
import { InvocationResultsService } from './services/invocation-results.service'
import { IdempotentJobQueue } from './services/job-queue/job-queue.interface'
import { createInvocationSanitizer } from './services/job-queue/shared'
import { GroupsManagerService } from './services/managers/groups-manager.service'
import { PersonsManagerService } from './services/managers/persons-manager.service'
import { TeamWorkflowsConfigService } from './services/managers/team-workflows-config.service'
import { S3AttachmentStore } from './services/messaging/attachment-store'
import { ATTACHMENT_VERIFICATION_DEADLINE_MS, AttachmentUploads } from './services/messaging/attachment-uploads'
import { EmailStatusService } from './services/messaging/email-status.service'
import { EmailSuppressionService } from './services/messaging/email-suppression.service'
import { EmailValidationService } from './services/messaging/email-validation.service'
import {
    SANDBOX_CODE_SEND_REFUSAL_STATUS,
    refuseSandboxCodeSends,
    senderOfCodeSend,
} from './services/messaging/sandbox/sandbox-code-send'
import { deadlineAfter } from './utils/deadline'
import { EncryptedFields } from './utils/encryption-utils'
import { PosthogJwtAudience } from './utils/jwt-utils'
import { ScopedServiceJwt } from './utils/scoped-service-jwt'
import { verifyScopedWorkflowJwt } from './utils/verify-scoped-workflow-jwt'

// Code send fields that each team gets only once its email workers can send them.
const CALLER_EMAIL_FIELDS = ['headers', 'tags'] as const

const TRANSACTIONAL_SEND_REFUSAL_STATUS: Record<TransactionalSendRefusal, number> = {
    idempotency_key_reused: 422,
    intake_unavailable: 503,
    invalid_request: 400,
    not_sendable: 400,
    sending_suspended: 422,
    sending_paused: 422,
    recipient_suppressed: 422,
    quota_limited: 429,
    recipient_unreachable: 422,
    invalid_scheduled_at: 400,
    ...SANDBOX_CODE_SEND_REFUSAL_STATUS,
}

type SendReply = { outcome: TransactionalEmailOutcome; status: number; body: Record<string, unknown> }

const sendReplyOf = (result: TransactionalSendResult): SendReply => {
    if ('invocationId' in result) {
        return {
            outcome: result.outcome,
            status: 202,
            body: {
                status: result.scheduledAt ? 'scheduled' : 'queued',
                invocation_id: result.invocationId,
                scheduled_at: result.scheduledAt,
                replayed: result.outcome === 'replayed',
                ...result.replyFields,
                ...(result.senderKind ? { sender_kind: result.senderKind } : {}),
            },
        }
    }
    if ('refused' in result) {
        return { outcome: result.refused.body.error, status: result.refused.status, body: result.refused.body }
    }
    return {
        outcome: result.outcome,
        status: TRANSACTIONAL_SEND_REFUSAL_STATUS[result.outcome],
        body: { error: result.outcome, ...(result.outcome === 'invalid_scheduled_at' && { reason: 'too_far' }) },
    }
}

// Signup accepts some addresses this check refuses, and no retry can fix an address.
const invalidSendReplyOf = (error: z.ZodError, context: Record<string, unknown>): SendReply => {
    const issues = error.issues
    if (issues.every(isRecipientFormatIssue)) {
        return { outcome: 'recipient_unreachable', status: 422, body: { error: 'recipient_unreachable' } }
    }
    // Paths and codes only: the values include the recipient's address.
    logger.warn('⚠️', 'Transactional email request failed validation', {
        ...context,
        issues: issues.map((issue) => ({ path: issue.path.join('.'), code: issue.code })),
    })
    return { outcome: 'invalid_request', status: 400, body: { error: error.message } }
}

const invalidSlotReplyOf = (error: z.ZodError, context: Record<string, unknown>): SendReply => {
    const reply = invalidSendReplyOf(error, context)
    return reply.outcome === 'invalid_request' ? { ...reply, body: { error: 'invalid_recipient' } } : reply
}

export type TransactionalEmailRouterDeps = Pick<
    CdpConsumerBaseDeps,
    'teamManager' | 'integrationManager' | 'quotaLimiting' | 'postgres'
> & {
    emailAttachmentsValkey?: RedisV2 | null
}

export type TransactionalEmailRouterServices = {
    hogflowQueue: IdempotentJobQueue
    batchResolverProducer: CyclotronV2JobProducer | null
    hogFlowManager: HogFlowManagerService
    hogFlowFunctionsService: HogFlowFunctionsService
    groupsManager: GroupsManagerService
    personsManager: PersonsManagerService
    outputs: CdpOutputs
    emailStatusService: EmailStatusService
    teamWorkflowsConfigService: TeamWorkflowsConfigService
    emailSuppressionService: EmailSuppressionService
    emailValidationService: EmailValidationService
    invocationResultsService: InvocationResultsService
    attachmentStore: S3AttachmentStore | null
}

type AsyncHandler = (
    fn: (req: ModifiedRequest, res: express.Response) => Promise<void>
) => (req: ModifiedRequest, res: express.Response, next: express.NextFunction) => Promise<void>

export class TransactionalEmailRouter {
    private hogflowQueue: IdempotentJobQueue
    private batchResolverProducer: CyclotronV2JobProducer | null
    private hogFlowManager: HogFlowManagerService
    private emailBodySizing: TransactionalEmailBodySizing
    private outputs: CdpOutputs
    private emailStatusService: EmailStatusService
    private teamWorkflowsConfigService: TeamWorkflowsConfigService
    private emailSuppressionService: EmailSuppressionService
    private emailValidationService: EmailValidationService
    private invocationResultsService: InvocationResultsService
    private fingerprintSigner: EncryptedFields
    private sealedFingerprintSigner?: EncryptedFields
    private transactionalEmailJwt: ScopedServiceJwt
    private manageTransactionalEmailJwt: ScopedServiceJwt
    private transactionalEmailBatchCapacity: BatchCapacity
    private attachmentUploads: AttachmentUploads
    private callerEmailFieldsTeams: ValueMatcher<number>

    constructor(
        private config: PluginsServerConfig,
        private deps: TransactionalEmailRouterDeps,
        services: TransactionalEmailRouterServices
    ) {
        this.hogflowQueue = services.hogflowQueue
        this.batchResolverProducer = services.batchResolverProducer
        this.hogFlowManager = services.hogFlowManager
        this.emailBodySizing = new TransactionalEmailBodySizing(
            config,
            services.hogFlowFunctionsService,
            services.groupsManager,
            services.personsManager
        )
        this.outputs = services.outputs
        this.emailStatusService = services.emailStatusService
        this.teamWorkflowsConfigService = services.teamWorkflowsConfigService
        this.emailSuppressionService = services.emailSuppressionService
        this.emailValidationService = services.emailValidationService
        this.invocationResultsService = services.invocationResultsService
        // A fingerprint hashes the request, login code included, so new ones are signed with the sealed state keys. The
        // shared keys come last, so a claim signed with them before this change still replays.
        this.fingerprintSigner = new EncryptedFields(
            [config.CDP_SEALED_STATE_KEYS, config.ENCRYPTION_SALT_KEYS].filter(Boolean).join(',')
        )
        this.sealedFingerprintSigner = config.CDP_SEALED_STATE_KEYS
            ? new EncryptedFields(config.CDP_SEALED_STATE_KEYS)
            : undefined
        this.transactionalEmailJwt = new ScopedServiceJwt(
            PosthogJwtAudience.WORKFLOWS_SEND_TRANSACTIONAL_EMAIL,
            config.WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET || ''
        )
        this.manageTransactionalEmailJwt = new ScopedServiceJwt(
            PosthogJwtAudience.WORKFLOWS_MANAGE_TRANSACTIONAL_EMAIL,
            config.WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET || ''
        )
        this.transactionalEmailBatchCapacity = new BatchCapacity(config.CDP_TRANSACTIONAL_EMAIL_BATCH_MAX_REQUESTS)
        this.attachmentUploads = new AttachmentUploads(services.attachmentStore, deps.emailAttachmentsValkey ?? null, {
            teams: config.CDP_EMAIL_ATTACHMENTS_TEAMS,
            maxBytesPerTeamDay: config.CDP_EMAIL_ATTACHMENTS_UPLOAD_MAX_BYTES_PER_TEAM_DAY,
        })
        this.callerEmailFieldsTeams = buildIntegerMatcher(config.CDP_EMAIL_CALLER_FIELDS_TEAMS, true)
    }

    mount(router: express.Router, asyncHandler: AsyncHandler): void {
        router.post(
            '/api/projects/:team_id/hog_flows/:id/transactional_email',
            asyncHandler(this.postTransactionalEmail(TransactionalEmailRequestSchema, TEMPLATE_SEND_TOKEN_CLAIMS))
        )
        router.post(
            '/api/projects/:team_id/hog_flows/:id/transactional_email/send',
            asyncHandler(this.postTransactionalEmail(AcceptedSendRequestSchema, CODE_SEND_TOKEN_CLAIMS))
        )
        router.post(
            '/api/projects/:team_id/hog_flows/:id/transactional_email/batch',
            asyncHandler(this.postTransactionalEmailBatch(TemplateBatchRequestSchema, TEMPLATE_BATCH_TOKEN_CLAIMS))
        )
        router.post(
            '/api/projects/:team_id/hog_flows/:id/transactional_email/send/batch',
            asyncHandler(this.postTransactionalEmailBatch(CodeSendBatchRequestSchema, CODE_SEND_BATCH_TOKEN_CLAIMS))
        )
        router.post(
            '/api/projects/:team_id/transactional_email/attachments/uploads',
            asyncHandler(this.postAttachmentUploads)
        )
        router.post(
            '/api/projects/:team_id/transactional_emails/:message_id/cancel',
            asyncHandler(this.postTransactionalEmailCancel)
        )
        router.post(
            '/api/projects/:team_id/transactional_emails/:message_id/reschedule',
            asyncHandler(this.postTransactionalEmailReschedule)
        )
    }

    // Run a transactional email's workflow once. Django checks the template and the workflow, then calls this
    // once per send. The job goes straight onto the email queue's fast lane.
    //
    // Auth: a per-call JWT minted by Django on its own audience and key, pinned to the team and the workflow,
    // never the fleet-wide internal secret.
    private postTransactionalEmail =
        (schema: z.ZodType<TransactionalEmailRequest, unknown>, tokenClaims: Record<string, string | undefined>) =>
        async (req: ModifiedRequest, res: express.Response): Promise<any> => {
            const verificationDeadline = deadlineAfter(ATTACHMENT_VERIFICATION_DEADLINE_MS)
            const stages = new TransactionalEmailStageTimer()
            const reply = (outcome: TransactionalEmailOutcome, status: number, body: Record<string, unknown>) => {
                transactionalEmailRequestsTotal.inc({ outcome, route: 'single' })
                return res.status(status).json(body)
            }
            const replyWith = ({ outcome, status, body }: SendReply) => reply(outcome, status, body)
            try {
                stages.start('auth')
                if (!this.transactionalEmailJwt.enabled) {
                    return reply('not_configured', 503, {
                        error: 'Transactional email auth not configured (WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET unset)',
                    })
                }
                if (
                    !verifyScopedWorkflowJwt(this.transactionalEmailJwt, req, res, 'transactional email', tokenClaims)
                ) {
                    transactionalEmailRequestsTotal.inc({ outcome: 'unauthorized', route: 'single' })
                    return
                }
                stages.start('validate')
                const parsed = schema.safeParse(req.body)
                if (!parsed.success) {
                    return replyWith(
                        invalidSendReplyOf(parsed.error, { team_id: req.params.team_id, hog_flow_id: req.params.id })
                    )
                }
                const { send } = parsed.data
                const senderLookup = send?.from
                    ? this.deps.integrationManager.getCheckingPrimaryOnMiss(send.from.integrationId)
                    : Promise.resolve(null)
                // Several answers return before the sender lookup is awaited, so its failure must not go unhandled.
                senderLookup.catch(() => undefined)
                const answer = (result: TransactionalSendResult) => replyWith(sendReplyOf(result))
                const sends = this.transactionalSendsForRequest()
                const recalled = await sends.recall(
                    parseInt(req.params.team_id),
                    req.params.id,
                    parsed.data,
                    stages,
                    senderLookup
                )
                if (recalled) {
                    return answer(recalled)
                }
                const references = send?.attachments ?? []
                if (references.length > 0 && !this.attachmentUploads.isAllowed(parseInt(req.params.team_id))) {
                    return reply('field_not_accepted', 400, { error: 'field_not_accepted' })
                }
                const callerField = CALLER_EMAIL_FIELDS.find((field) => send?.[field])
                if (callerField && !this.callerEmailFieldsTeams(parseInt(req.params.team_id))) {
                    const issue = { code: 'unrecognized_keys', path: ['send'], keys: [callerField] }
                    return reply('field_not_accepted', 400, { error: JSON.stringify([issue]) })
                }

                stages.start('load')
                const teamLookup = this.deps.teamManager.getTeam(parseInt(req.params.team_id)).catch(() => null)
                const hogFlowLookup = this.hogFlowManager.getHogFlowCheckingPrimaryOnMiss(req.params.id)
                // A missing team returns before the workflow lookup is awaited, so its failure must not go unhandled.
                hogFlowLookup.catch(() => undefined)
                const team = await teamLookup
                if (!team) {
                    return reply('not_found', 404, { error: 'Team not found' })
                }
                const hogFlow = await hogFlowLookup
                if (!hogFlow || hogFlow.team_id !== team.id) {
                    return reply('not_found', 404, { error: 'Workflow not found' })
                }
                if (hogFlow.trigger?.type !== 'api') {
                    return reply('not_sendable', 400, { error: 'not_sendable' })
                }
                const sender = send ? senderOfCodeSend(team.id, send, await senderLookup) : undefined
                const filesShape = references.length > 0 ? filesWorkflowShape(hogFlow) : null

                return answer(
                    await sends.accept(
                        team,
                        hogFlow,
                        parsed.data,
                        stages,
                        {
                            shape: filesShape,
                            sizeMessageBodies: (invocation, emailStep, deadline) =>
                                this.emailBodySizing.messageBodyBytes(hogFlow, invocation, emailStep, deadline),
                            deadline: verificationDeadline,
                        },
                        sender
                    )
                )
            } catch (e) {
                logger.error('Error queueing transactional email', {
                    error: e instanceof Error ? e.message : String(e),
                })
                return reply('error', 500, { error: e instanceof Error ? e.message : String(e) })
            } finally {
                stages.finish()
            }
        }

    private postTransactionalEmailBatch =
        (schema: z.ZodType<TransactionalEmailBatchRequest, unknown>, tokenClaims: Record<string, string>) =>
        async (req: ModifiedRequest, res: express.Response): Promise<any> => {
            const publishBy = performance.now() + BATCH_PUBLISH_DEADLINE_MS
            const stages = new TransactionalEmailStageTimer('batch')
            const refuse = (outcome: string, status: number, body: Record<string, unknown>) => {
                transactionalEmailBatchRequestsTotal.inc({ outcome })
                return res.status(status).json(body)
            }
            if (!this.transactionalEmailJwt.enabled) {
                return refuse('not_configured', 503, {
                    error: 'Transactional email auth not configured (WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET unset)',
                })
            }
            stages.start('auth')
            let release: (() => void) | null = null
            try {
                if (
                    !verifyScopedWorkflowJwt(
                        this.transactionalEmailJwt,
                        req,
                        res,
                        'transactional email batch',
                        tokenClaims
                    )
                ) {
                    transactionalEmailBatchRequestsTotal.inc({ outcome: 'unauthorized' })
                    return
                }
                release = this.transactionalEmailBatchCapacity.admit(parseInt(req.params.team_id))
                if (!release) {
                    return refuse('over_capacity', 503, { error: 'over_capacity' })
                }
                stages.start('validate')
                const parsed = schema.safeParse(req.body)
                if (!parsed.success) {
                    logger.warn('⚠️', 'Transactional email batch failed validation', {
                        team_id: req.params.team_id,
                        hog_flow_id: req.params.id,
                        issues: parsed.error.issues.map((issue) => ({ path: issue.path.join('.'), code: issue.code })),
                    })
                    return refuse('invalid_request', 400, { error: 'invalid_request' })
                }
                const batch = parsed.data
                if (exceedsCopyLimits(batch)) {
                    return refuse('too_large', 413, { error: 'too_large' })
                }
                const teamId = parseInt(req.params.team_id)

                stages.start('load')
                const [team, hogFlow, integration] = await Promise.all([
                    this.deps.teamManager.getTeam(teamId),
                    this.hogFlowManager.getHogFlowCheckingPrimaryOnMiss(req.params.id),
                    batch.send?.from
                        ? this.deps.integrationManager.getCheckingPrimaryOnMiss(batch.send.from.integrationId)
                        : Promise.resolve(null),
                ])
                if (!team) {
                    return refuse('not_found', 404, { error: 'Team not found' })
                }
                // A single send answers 404 here, which Django retries. A batch refuses for good: the workflow is gone
                // for every recipient.
                if (!hogFlow || hogFlow.team_id !== team.id || hogFlow.trigger?.type !== 'api') {
                    return refuse('not_sendable', 400, { error: 'not_sendable' })
                }

                stages.start('validate')
                const keyed: KeyedTransactionalEmailRequest[] = []
                const slots = batch.recipients.map((recipient): number | SendReply => {
                    const request = BatchSlotRequestSchema.safeParse(slotRequestOf(batch, recipient))
                    return request.success
                        ? keyed.push(request.data) - 1
                        : invalidSlotReplyOf(request.error, { team_id: teamId, hog_flow_id: hogFlow.id })
                })
                const sender = batch.send
                    ? senderOfCodeSend(team.id, batch.send, integration)
                    : { kind: 'own' as const }
                const accepted = await this.transactionalSendsForRequest().acceptBatch(
                    team,
                    hogFlow,
                    keyed,
                    stages,
                    sender,
                    publishBy
                )
                if ('refused' in accepted) {
                    const status =
                        accepted.refused === 'deadline_exceeded'
                            ? 503
                            : TRANSACTIONAL_SEND_REFUSAL_STATUS[accepted.refused]
                    return refuse(accepted.refused, status, { error: accepted.refused })
                }
                const results = batch.recipients.map((recipient, i) => {
                    const slot = slots[i]
                    const { outcome, status, body } =
                        typeof slot === 'number' ? sendReplyOf(accepted.results[slot]) : slot
                    transactionalEmailRequestsTotal.inc({ outcome, route: 'batch' })
                    return {
                        status,
                        body: { invocation_id: transactionalEmailRunId(team.id, recipient.idempotency_key), ...body },
                    }
                })
                transactionalEmailBatchRequestsTotal.inc({ outcome: 'answered' })
                return res.status(200).json({ results })
            } catch (e) {
                logger.error('Error running a transactional email batch', {
                    error: e instanceof Error ? e.message : String(e),
                })
                return refuse('error', 500, { error: 'internal_error' })
            } finally {
                stages.finish()
                release?.()
            }
        }

    private postAttachmentUploads = async (req: ModifiedRequest, res: express.Response): Promise<any> => {
        if (!this.transactionalEmailJwt.enabled) {
            return res.status(503).json({
                error: 'Transactional email auth not configured (WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET unset)',
            })
        }
        if (
            !verifyScopedWorkflowJwt(
                this.transactionalEmailJwt,
                req,
                res,
                'attachment upload',
                ATTACHMENT_UPLOAD_TOKEN_CLAIMS
            )
        ) {
            return
        }
        const { status, body } = await this.attachmentUploads.prepare(parseInt(req.params.team_id), req.body)
        return res.status(status).json(body)
    }

    private refusalDeadline?: () => Promise<void>

    private transactionalSendsForRequest(): TransactionalSends {
        return new TransactionalSends({
            refusalDeadline: this.refusalDeadline,
            siteUrl: this.config.SITE_URL ?? 'http://localhost:8000',
            encryptedFields: this.fingerprintSigner,
            sealedFingerprintSigner: this.sealedFingerprintSigner,
            runIntake: new RunIntake({
                hogflowQueue: this.hogflowQueue,
                producer: new IntakeProducer(
                    this.outputs,
                    undefined,
                    createInvocationSanitizer(this.config).seal,
                    intakeClusterOf(this.config)
                ),
            }),
            emailStatus: this.emailStatusService,
            teamWorkflowsConfig: this.teamWorkflowsConfigService,
            emailSuppression: this.emailSuppressionService,
            emailValidation: this.emailValidationService,
            quotaLimiting: this.deps.quotaLimiting,
            attachmentUploads: this.attachmentUploads,
            refuseSandboxSends: (teamId, recipients) =>
                refuseSandboxCodeSends(this.deps.postgres, {
                    enabled: this.config.WORKFLOWS_SANDBOX_SENDER_ENABLED,
                    teamId,
                    recipients,
                    tenantName: this.config.SES_SANDBOX_TENANT_NAME,
                }),
        })
    }

    private postTransactionalEmailCancel = async (req: ModifiedRequest, res: express.Response): Promise<any> => {
        return await this.manageScheduledSend(req, res, 'cancel', async (sends, teamId, messageId) => {
            const result = await sends.cancel(teamId, messageId)
            switch (result.outcome) {
                case 'canceled':
                    return res.status(200).json({ id: messageId, status: 'canceled' })
                case 'claimed':
                    return res.status(409).json({ error: 'already_sending' })
                case 'not_found':
                    return res.status(404).json({ error: 'not_found' })
            }
        })
    }

    private postTransactionalEmailReschedule = async (req: ModifiedRequest, res: express.Response): Promise<any> => {
        return await this.manageScheduledSend(req, res, 'reschedule', async (sends, teamId, messageId) => {
            const parsed = RescheduleRequestSchema.safeParse(req.body)
            if (!parsed.success) {
                return res.status(400).json({ error: 'invalid_request' })
            }
            const result = await sends.reschedule(teamId, messageId, new Date(parsed.data.scheduled_at))
            switch (result.outcome) {
                case 'rescheduled':
                    return res
                        .status(200)
                        .json({ id: messageId, status: 'scheduled', scheduled_at: result.scheduledAt })
                case 'invalid_scheduled_at':
                    return res.status(400).json({ error: 'invalid_scheduled_at', reason: 'too_far' })
                case 'claimed':
                    return res.status(409).json({ error: 'already_sending' })
                case 'canceled':
                    return res.status(409).json({ error: 'canceled' })
                case 'not_found':
                    return res.status(404).json({ error: 'not_found' })
            }
        })
    }

    private async manageScheduledSend(
        req: ModifiedRequest,
        res: express.Response,
        label: string,
        handle: (sends: ScheduledTransactionalSends, teamId: number, messageId: string) => Promise<unknown>
    ): Promise<unknown> {
        try {
            if (!this.manageTransactionalEmailJwt.enabled) {
                return res.status(503).json({
                    error: 'Transactional email auth not configured (WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET unset)',
                })
            }
            if (
                !verifyScopedWorkflowJwt(this.manageTransactionalEmailJwt, req, res, `transactional email ${label}`, {
                    message_id: req.params.message_id,
                    action: label,
                })
            ) {
                return
            }
            if (!this.batchResolverProducer) {
                return res.status(503).json({
                    error: 'Cyclotron producer not initialized (CYCLOTRON_NODE_DATABASE_URL unset)',
                })
            }
            const sends = new ScheduledTransactionalSends({
                jobs: this.batchResolverProducer,
                hogFlows: this.hogFlowManager,
                invocationResults: this.invocationResultsService,
                emailStatus: this.emailStatusService,
                stateOpener: new EncryptedFields(this.config.CDP_SEALED_STATE_KEYS),
            })
            return await handle(sends, parseInt(req.params.team_id), req.params.message_id)
        } catch (e) {
            logger.error(`Error handling transactional email ${label}`, {
                error: e instanceof Error ? e.message : String(e),
            })
            return res.status(500).json({ error: e instanceof Error ? e.message : String(e) })
        }
    }
}
