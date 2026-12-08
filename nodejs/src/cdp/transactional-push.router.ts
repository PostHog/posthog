import { DateTime } from 'luxon'
import express from 'ultimate-express'

import { ModifiedRequest } from '~/common/api/router'
import type { RedisV2 } from '~/common/redis/redis-v2'
import { logger } from '~/common/utils/logger'
import { UUIDT } from '~/common/utils/utils'

import { PluginsServerConfig } from '../types'
import { CdpCoreServices, CdpOutputs } from './cdp-services'
import { CdpConsumerBaseDeps } from './consumers/cdp-base.consumer'
import { IntakeProducer, intakeClusterOf } from './intake/intake-producer'
import { INTAKE_MESSAGE_MAX_DEPTH, nestsDeeperThan } from './intake/message'
import { Run, RunIntake } from './intake/run-intake'
import { createHogFlowInvocation } from './services/hogflows/hogflow-executor.service'
import { HogFlowManagerService } from './services/hogflows/hogflow-manager.service'
import { checkHogFlowQuotaLimits } from './services/hogflows/hogflow-quota-limiting'
import {
    TRANSACTIONAL_PUSH_EVENT,
    TRANSACTIONAL_PUSH_MAX_BODY_BYTES,
    TransactionalPushOutcome,
    TransactionalPushRequestSchema,
    expiresBeforeItsUseRecord,
    isTokenForBody,
    isTokenForPerson,
    normalizedChannels,
    pushChannelsOf,
    pushStepDigestOf,
    sendsOnePushToRequestPerson,
    transactionalPushFingerprints,
    transactionalPushRequestsTotal,
    transactionalPushRunId,
    useTransactionalPushToken,
    withinTeamPushRate,
} from './services/hogflows/transactional-push'
import { IdempotentJobQueue } from './services/job-queue/job-queue.interface'
import { createInvocationSanitizer } from './services/job-queue/shared'
import { HogFunctionInvocationGlobals } from './types'
import { asyncHandler } from './utils/async-handler'
import { EncryptedFields } from './utils/encryption-utils'
import { convertToHogFunctionFilterGlobal } from './utils/hog-function-filtering'
import { PosthogJwtAudience } from './utils/jwt-utils'
import { ScopedServiceJwt } from './utils/scoped-service-jwt'
import { verifyScopedWorkflowJwt } from './utils/verify-scoped-workflow-jwt'

export type TransactionalPushRouterDeps = Pick<CdpConsumerBaseDeps, 'teamManager' | 'quotaLimiting'>

export type TransactionalPushRouterServices = Pick<CdpCoreServices, 'hogFlowManager' | 'outputs' | 'redis'> & {
    hogflowQueue: IdempotentJobQueue
}

export class TransactionalPushRouter {
    private hogflowQueue: IdempotentJobQueue
    private hogFlowManager: HogFlowManagerService
    private outputs: CdpOutputs
    private redis: RedisV2
    private fingerprintSigner: EncryptedFields
    private transactionalPushJwt: ScopedServiceJwt

    constructor(
        private config: PluginsServerConfig,
        private deps: TransactionalPushRouterDeps,
        services: TransactionalPushRouterServices
    ) {
        this.hogflowQueue = services.hogflowQueue
        this.hogFlowManager = services.hogFlowManager
        this.outputs = services.outputs
        this.redis = services.redis
        // Every key, so a claim made before a key rotation still replays. A push is refused without these keys, so the
        // signer always has one.
        this.fingerprintSigner = new EncryptedFields(config.CDP_SEALED_STATE_KEYS || '')
        this.transactionalPushJwt = new ScopedServiceJwt(
            PosthogJwtAudience.WORKFLOWS_SEND_TRANSACTIONAL_PUSH,
            config.WORKFLOWS_TRANSACTIONAL_PUSH_JWT_SECRET || ''
        )
    }

    mount(router: express.Router): void {
        router.post('/api/projects/:team_id/hog_flows/:id/transactional_push', asyncHandler(this.postTransactionalPush))
    }

    private postTransactionalPush = async (req: ModifiedRequest, res: express.Response): Promise<any> => {
        const reply = (outcome: TransactionalPushOutcome, status: number, body: Record<string, unknown>) => {
            transactionalPushRequestsTotal.inc({ outcome })
            return res.status(status).json(body)
        }
        try {
            if (!this.transactionalPushJwt.enabled) {
                logger.error('🔑', 'Transactional push refused: WORKFLOWS_TRANSACTIONAL_PUSH_JWT_SECRET is unset')
                return reply('not_configured', 503, {
                    error: 'Transactional push auth not configured (WORKFLOWS_TRANSACTIONAL_PUSH_JWT_SECRET unset)',
                })
            }
            const claims = verifyScopedWorkflowJwt(this.transactionalPushJwt, req, res, 'transactional push')
            if (!claims) {
                transactionalPushRequestsTotal.inc({ outcome: 'unauthorized' })
                return
            }
            // Refused before the body is hashed or sealed. Django refuses message data this large before sending.
            if (Buffer.byteLength(req.rawBody ?? '', 'utf8') > TRANSACTIONAL_PUSH_MAX_BODY_BYTES) {
                return reply('message_too_large', 413, { error: 'message_too_large' })
            }
            const parsed = TransactionalPushRequestSchema.safeParse(req.body)
            if (!parsed.success) {
                logger.warn('⚠️', 'Transactional push request failed validation', {
                    team_id: req.params.team_id,
                    hog_flow_id: req.params.id,
                    issues: parsed.error.issues.map((issue) => ({ path: issue.path.join('.'), code: issue.code })),
                })
                return reply('invalid_request', 400, { error: 'invalid_request' })
            }
            // The fingerprint walks the variables recursively, so a payload nested this deep would overflow the stack.
            if (nestsDeeperThan(parsed.data.variables, INTAKE_MESSAGE_MAX_DEPTH)) {
                return reply('invalid_request', 400, { error: 'invalid_request' })
            }
            const unauthorized = { error: 'Unauthorized: Invalid transactional push token' }
            if (
                !isTokenForPerson(
                    claims,
                    parsed.data.distinct_id,
                    this.config.WORKFLOWS_TRANSACTIONAL_PUSH_JWT_SECRET || ''
                ) ||
                !isTokenForBody(claims, req.rawBody, this.config.WORKFLOWS_TRANSACTIONAL_PUSH_JWT_SECRET || '') ||
                !expiresBeforeItsUseRecord(claims) ||
                typeof claims.jti !== 'string' ||
                !claims.jti
            ) {
                return reply('unauthorized', 401, unauthorized)
            }
            let tokenUse: 'first_use' | 'used'
            let rate: 'within' | 'over' = 'within'
            try {
                tokenUse = await useTransactionalPushToken(this.redis, claims.jti)
                // Counted after the token's first use, so replaying a copied token can't spend the project's rate.
                if (tokenUse === 'first_use') {
                    rate = await withinTeamPushRate(this.redis, parseInt(req.params.team_id))
                }
            } catch (error) {
                logger.error('🔑', 'Transactional push token check failed', {
                    error: error instanceof Error ? error.message : String(error),
                })
                return reply('token_check_unavailable', 503, { error: 'token_check_unavailable' })
            }
            if (tokenUse === 'used') {
                return reply('token_reused', 401, unauthorized)
            }
            if (rate === 'over') {
                return reply('rate_limited', 429, { error: 'rate_limited' })
            }
            const { distinct_id: distinctId, variables, idempotency_key: idempotencyKey } = parsed.data

            const team = await this.deps.teamManager.getTeam(parseInt(req.params.team_id))
            if (!team) {
                return reply('not_found', 404, { error: 'Team not found' })
            }
            const hogFlow = await this.hogFlowManager.getHogFlowCheckingPrimaryOnMiss(req.params.id)
            if (!hogFlow || hogFlow.team_id !== team.id) {
                return reply('not_found', 404, { error: 'Workflow not found' })
            }

            const { seal, sealing } = createInvocationSanitizer(this.config)
            // Any push may be marked sensitive mid-request, so none goes out unencrypted. Checked before the claim,
            // because claims made with the missing key would read as another request's.
            if (!sealing) {
                logger.error('🔑', 'Transactional push refused: CDP_SEALED_STATE_KEYS is unset')
                return reply('not_sealing', 503, { error: 'not_sealing' })
            }

            // Every send is claimed. The first one is stored with a new claim. The others match a claim signed before
            // a key rotation. A send without a key is claimed under its token, so a replayed token is refused by the
            // consumer even after Redis forgets the token's use.
            const fingerprints = transactionalPushFingerprints(this.fingerprintSigner, hogFlow.id, parsed.data)
            const runId = transactionalPushRunId(team.id, hogFlow.id, { idempotencyKey, tokenId: claims.jti })
            const answerClaim = (claimedFingerprint: string | undefined) =>
                claimedFingerprint !== undefined && fingerprints.includes(claimedFingerprint)
                    ? reply('replayed', 202, { status: 'queued', invocation_id: runId, replayed: true })
                    : reply('idempotency_key_reused', 422, { error: 'idempotency_key_reused' })
            const intake = this.transactionalPushIntakeForRequest(seal)
            // Checked before the workflow, so a retry still gets its answer after someone turns the workflow off.
            const recalled = await intake.recallWithin({ runId, fingerprint: fingerprints[0] }, 'transactional-push')
            if (recalled.status !== 'absent') {
                return idempotencyKey
                    ? answerClaim(recalled.claimedFingerprint)
                    : reply('token_reused', 401, unauthorized)
            }
            if (
                hogFlow.trigger?.type !== 'api' ||
                hogFlow.status !== 'active' ||
                !sendsOnePushToRequestPerson(hogFlow)
            ) {
                return reply('not_sendable', 400, { error: 'not_sendable' })
            }
            const expectedChannels = parsed.data.expected_channels
            if (expectedChannels !== undefined && normalizedChannels(expectedChannels) !== pushChannelsOf(hogFlow)) {
                return reply('template_changed', 409, { error: 'template_changed' })
            }

            const event: HogFunctionInvocationGlobals['event'] = {
                uuid: new UUIDT().toString(),
                event: TRANSACTIONAL_PUSH_EVENT,
                distinct_id: distinctId,
                timestamp: DateTime.now().toISO(),
                url: '',
                properties: {},
                elements_chain: '',
            }
            const triggerGlobals: HogFunctionInvocationGlobals = {
                event,
                project: {
                    id: team.id,
                    name: team.name,
                    url: `${this.config.SITE_URL ?? 'http://localhost:8000'}/project/${team.id}`,
                },
                variables,
            }
            const filterGlobals = convertToHogFunctionFilterGlobal({ event, person: undefined, groups: {}, variables })
            const invocation = createHogFlowInvocation(triggerGlobals, hogFlow, filterGlobals)
            invocation.state.triggerMetricPending = true
            invocation.state.transactionalPush = true
            invocation.state.transactionalPushStep = pushStepDigestOf(hogFlow)
            invocation.id = runId

            if ((await checkHogFlowQuotaLimits(hogFlow, team.id, this.deps.quotaLimiting)).isLimited) {
                return reply('quota_limited', 429, { error: 'quota_limited' })
            }
            const run: Run = { kind: 'transactional-push', invocation, claim: { fingerprint: fingerprints[0] } }

            switch (await intake.produce(run)) {
                case 'accepted':
                    return reply('queued', 202, { status: 'queued', invocation_id: invocation.id, replayed: false })
                case 'unavailable':
                    return reply('intake_unavailable', 503, { error: 'intake_unavailable' })
                case 'too_large':
                    return reply('message_too_large', 413, { error: 'message_too_large' })
                case 'invalid':
                    return reply('invalid_request', 400, { error: 'invalid_request' })
            }
        } catch (e) {
            logger.error('Error queueing transactional push', { error: e instanceof Error ? e.message : String(e) })
            return reply('error', 500, { error: 'internal_error' })
        }
    }

    private transactionalPushIntakeForRequest(seal: ReturnType<typeof createInvocationSanitizer>['seal']): RunIntake {
        return new RunIntake({
            hogflowQueue: this.hogflowQueue,
            producer: new IntakeProducer(this.outputs, undefined, seal, intakeClusterOf(this.config)),
        })
    }
}
