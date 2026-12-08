import { createHmac, timingSafeEqual } from 'crypto'
import { Counter } from 'prom-client'
import { z } from 'zod'

import { keyedRunId } from '~/cdp/intake/run-intake'
import { HogFlow } from '~/cdp/schema/hogflow'
import { RedisV2 } from '~/common/redis/redis-v2'

import { EncryptedFields } from '../../utils/encryption-utils'
import { parseJwtKeys } from '../../utils/jwt-utils'
import { NATIVE_PUSH_TEMPLATE_ID } from '../../utils/push-subscription-utils'
import { CLOCK_TOLERANCE_SECONDS } from '../../utils/scoped-service-jwt'
import { requestFingerprint } from './idempotency-keys'

export const TRANSACTIONAL_PUSH_EVENT = '$transactional_push'

// Never change it: a retry inside the claim's window would get another run id and send a second time.
export const TRANSACTIONAL_PUSH_RUN_SCOPE = 'transactional-push'

// Mirrors transactional_push_run_id in products/messaging/backend/services/transactional_push.py. A key claims a run
// for one workflow only, so a token for one workflow can't take a key another workflow will send with. A send without
// a key is claimed under its token, so a replay is refused even after Redis forgets the token's use.
export const transactionalPushRunId = (
    teamId: number,
    hogFlowId: string,
    { idempotencyKey, tokenId }: { idempotencyKey?: string; tokenId: string }
): string =>
    idempotencyKey
        ? keyedRunId(teamId, `${TRANSACTIONAL_PUSH_RUN_SCOPE}:${hogFlowId}`, idempotencyKey)
        : keyedRunId(teamId, `${TRANSACTIONAL_PUSH_RUN_SCOPE}-token:${hogFlowId}`, tokenId)

// The channels the push step sends through, in the shape a sender states the channels it reviewed.
export const pushChannelsOf = (hogFlow: HogFlow): string => {
    const push = hogFlow.actions.find((action) => action.type === 'function_push')
    const channels = push?.type === 'function_push' ? push.config.inputs?.channels?.value : undefined
    return normalizedChannels(channels)
}

export const normalizedChannels = (channels: unknown): string =>
    JSON.stringify(Array.isArray(channels) ? channels.map(String).sort() : [])

// The push step as the API accepted it. A run whose step changed while it waited is canceled, because a new body or
// channel could show the request's variables somewhere the sender did not review.
export const pushStepDigestOf = (hogFlow: HogFlow): string => {
    const push = hogFlow.actions.find((action) => action.type === 'function_push')
    return requestFingerprint(push?.config ?? null)
}

// Django caps a push's message data at 1 MiB, so anything near the intake's 1.5 MiB limit didn't come through Django.
export const TRANSACTIONAL_PUSH_MAX_BODY_BYTES = 1.25 * 1024 * 1024

// Longer than a token lives, clock tolerance included, so a token can't be used a second time before it expires.
const TOKEN_USE_TTL_SECONDS = 10 * 60

// Below Django's request timeout, so a stalled Redis can't queue a push Django already reported as failed.
const TOKEN_USE_DEADLINE_MS = 2000

// The record of a token's use lasts TOKEN_USE_TTL_SECONDS, so a token that lives longer could be used again after it.
// The verifier accepts a token for CLOCK_TOLERANCE_SECONDS past its expiry, so that counts toward its life too.
export const expiresBeforeItsUseRecord = (claims: Record<string, unknown>, nowMs = Date.now()): boolean =>
    typeof claims.exp === 'number' &&
    (claims.exp + CLOCK_TOLERANCE_SECONDS) * 1000 <= nowMs + TOKEN_USE_TTL_SECONDS * 1000

// Mirrors TRANSACTIONAL_PUSH_MAC_PURPOSES in posthog/plugins/plugin_server_api.py.
type TokenMacPurpose = 'body' | 'person'

// Keyed, because anyone holding a token reads its claims and could guess a short login code or a distinct ID from a
// plain hash. Each key is derived from a push signing key, so it signs nothing else and rotates with them.
export const transactionalPushMacs = (commaSeparatedKeys: string, purpose: TokenMacPurpose, value: string): string[] =>
    parseJwtKeys(commaSeparatedKeys).map((key) => {
        const purposeKey = createHmac('sha256', key)
            .update(`posthog:workflows:send_transactional_push:${purpose}`)
            .digest()
        return createHmac('sha256', purposeKey).update(value).digest('hex')
    })

const claimMatches = (
    claimed: unknown,
    commaSeparatedKeys: string,
    purpose: TokenMacPurpose,
    value: string | undefined
): boolean =>
    typeof value === 'string' &&
    typeof claimed === 'string' &&
    transactionalPushMacs(commaSeparatedKeys, purpose, value).some(
        (mac) => mac.length === claimed.length && timingSafeEqual(Buffer.from(mac), Buffer.from(claimed))
    )

export const isTokenForPerson = (claims: Record<string, unknown>, distinctId: string, commaSeparatedKeys: string) =>
    claimMatches(claims.person_mac, commaSeparatedKeys, 'person', distinctId)

// Django signs a MAC of the exact body it sends, so someone holding a token can't change the message before Django
// uses it.
export const isTokenForBody = (
    claims: Record<string, unknown>,
    rawBody: string | undefined,
    commaSeparatedKeys: string
) => claimMatches(claims.body_mac, commaSeparatedKeys, 'body', rawBody)

// Django mints a new token for every request, a retry included, so a token used twice was copied.
export const useTransactionalPushToken = async (redis: RedisV2, jti: string): Promise<'first_use' | 'used'> => {
    const result = await redis.useClient(
        { name: 'transactional-push-token-use', deadlineMs: TOKEN_USE_DEADLINE_MS },
        (client) => client.set(`@posthog/cdp/transactional-push-token/${jti}`, '1', 'EX', TOKEN_USE_TTL_SECONDS, 'NX')
    )
    return result === 'OK' ? 'first_use' : 'used'
}

// Twice the rate Django lets a project send at, so it binds only on requests that didn't come through Django's limits.
export const TRANSACTIONAL_PUSH_TEAM_REQUESTS_PER_MINUTE = 1200

export const withinTeamPushRate = async (
    redis: RedisV2,
    teamId: number,
    nowMs = Date.now()
): Promise<'within' | 'over'> => {
    const key = `@posthog/cdp/transactional-push-rate/${teamId}/${Math.floor(nowMs / 60_000)}`
    const results = await redis.usePipeline(
        { name: 'transactional-push-team-rate', deadlineMs: TOKEN_USE_DEADLINE_MS },
        (pipeline) => pipeline.incr(key).expire(key, 120)
    )
    const [error, count] = results?.[0] ?? [new Error('No answer from Redis'), undefined]
    if (error || typeof count !== 'number') {
        throw error ?? new Error('Unexpected answer from Redis')
    }
    return count > TRANSACTIONAL_PUSH_TEAM_REQUESTS_PER_MINUTE ? 'over' : 'within'
}

export const TransactionalPushRequestSchema = z.object({
    distinct_id: z.string().min(1).max(400),
    variables: z.record(z.string(), z.any()).default({}),
    idempotency_key: z.string().min(1).max(255).optional(),
    // The channels the sender reviewed. A send is refused when the step now goes through others.
    expected_channels: z
        .array(z.union([z.string(), z.number()]))
        .max(100)
        .optional(),
})

export type TransactionalPushRequest = z.infer<typeof TransactionalPushRequestSchema>

export type TransactionalPushOutcome =
    | 'queued'
    | 'replayed'
    | 'idempotency_key_reused'
    | 'not_configured'
    | 'not_sealing'
    | 'unauthorized'
    | 'token_reused'
    | 'token_check_unavailable'
    | 'rate_limited'
    | 'invalid_request'
    | 'not_found'
    | 'not_sendable'
    | 'template_changed'
    | 'quota_limited'
    | 'intake_unavailable'
    | 'message_too_large'
    | 'error'

export const transactionalPushRequestsTotal = new Counter({
    name: 'cdp_transactional_push_requests_total',
    help: 'Requests from Django to run a transactional push notification, by outcome. Every outcome except `queued` means this request queued no push.',
    labelNames: ['outcome'],
})

const FINGERPRINT_PURPOSE = 'transactional_push_idempotency_fingerprint'

// Keyed, because the variables can hold a short login code that anyone who reads the claims could guess offline from an
// unkeyed hash. One per key, so a claim signed before a key rotation still matches.
export const transactionalPushFingerprints = (
    signer: Pick<EncryptedFields, 'signatures'>,
    hogFlowId: string,
    { distinct_id, variables }: TransactionalPushRequest
): string[] => signer.signatures(FINGERPRINT_PURPOSE, requestFingerprint([hogFlowId, distinct_id, variables]))

// A generic function step can run the native push template too.
const isPushStep = (action: HogFlow['actions'][number]): boolean =>
    action.type === 'function_push' ||
    (action.type === 'function' && action.config.template_id === NATIVE_PUSH_TEMPLATE_ID)

// A token for one workflow can only run that workflow, so this only stops a push token reaching a workflow that
// someone changed to send something else.
export const sendsOnlyPush = (hogFlow: HogFlow): boolean => {
    const steps = hogFlow.actions.filter((action) => action.type !== 'trigger' && action.type !== 'exit')
    return steps.length > 0 && steps.every(isPushStep)
}

// Each templating mode reads the person's distinct id with its own syntax. In the other mode the same text is a literal.
const REQUEST_PERSON: Record<string, string[]> = {
    liquid: ['{{ event.distinct_id }}', '{{event.distinct_id}}'],
    hog: ['{event.distinct_id}'],
}

// The token is for one person, so a transactional push runs only a workflow whose one push step sends to the person
// the request names. The step must come right after the trigger, or the run would end without sending, and lead only
// to an exit, or the run could send it again.
export const sendsOnePushToRequestPerson = (hogFlow: HogFlow): boolean => {
    const steps = hogFlow.actions.filter((action) => action.type !== 'trigger' && action.type !== 'exit')
    // A mapping can override the step's channels or recipient, so a transactional push takes none.
    if (steps.length !== 1 || steps[0].type !== 'function_push' || steps[0].config.mappings?.length) {
        return false
    }
    const trigger = hogFlow.actions.find((action) => action.type === 'trigger')
    const next = hogFlow.edges.find((edge) => edge.from === trigger?.id && edge.type === 'continue')
    if (next?.to !== steps[0].id) {
        return false
    }
    const exits = new Set(hogFlow.actions.filter((action) => action.type === 'exit').map((action) => action.id))
    const afterPush = hogFlow.edges.filter((edge) => edge.from === steps[0].id)
    if (afterPush.length === 0 || !afterPush.every((edge) => exits.has(edge.to))) {
        return false
    }
    const recipient = steps[0].config.inputs?.distinctId
    const templating = recipient?.templating ?? 'hog'
    return typeof recipient?.value === 'string' && (REQUEST_PERSON[templating] ?? []).includes(recipient.value.trim())
}
