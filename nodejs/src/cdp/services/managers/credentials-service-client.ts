import { KeyObject, createPrivateKey, randomUUID, sign } from 'node:crypto'
import { readFile } from 'node:fs/promises'

import type { CommonConfig } from '~/common/config'
import { isProdEnv } from '~/common/utils/env-utils'
import { logger } from '~/common/utils/logger'
import { internalFetch } from '~/common/utils/request'

import { IntegrationReference, legacyIdOfReference, toIntegrationReference } from '../../utils/integration-reference'

// These values match what the credentials service verifies (services/credentials-service/src/auth/
// integrations.ts) and what the Django signer sends (posthog/integrations/backend/service_transport.py).
export const CREDENTIALS_SERVICE_INTEGRATIONS_AUDIENCE = 'posthog:credentials_service:integrations'
export const CREDENTIALS_SERVICE_TOKEN_ALGORITHM = 'EdDSA'
// The service rejects a token that lives longer than 60 seconds.
export const CREDENTIALS_SERVICE_TOKEN_LIFETIME_SECONDS = 60
export const CREDENTIALS_SERVICE_MAX_REFS = 200
export const CREDENTIALS_SERVICE_REQUEST_TIMEOUT_MS = 2000
// 200 resolved rows with large configs stay well below this cap.
export const CREDENTIALS_SERVICE_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
export const CREDENTIALS_SERVICE_KEY_RETRY_MS = 60_000
// The same name as `CredentialsCaller.CDP` in Django. The service writes it to the audit log only.
export const CREDENTIALS_SERVICE_DEFAULT_CALLER = 'cdp'

const RESOLVE_PATH = '/v1/integrations/resolve'
// The codes of `services/credentials-service/src/integrations/errors.ts` and of its auth layer. A log
// line carries only a code from this list, so a faulty proxy cannot put free text into a log.
const SERVICE_ERROR_CODES: ReadonlySet<string> = new Set([
    'not_found',
    'conflict',
    'version_mismatch',
    'forbidden_op',
    'forbidden_kind',
    'forbidden_ref',
    'unsupported_auth_type',
    'unreadable_secret',
    'validation',
    'kms_unavailable',
    'unauthorized',
    'internal',
])
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/

export type CredentialsServiceClientConfig = Pick<
    CommonConfig,
    'CREDENTIALS_SERVICE_URL' | 'CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH'
>

/** The JSON form of one row in the service (`IntegrationRecordJson` in the service). It holds no secret. */
export type CredentialsServiceRecord = {
    id: string
    legacy_id: number | null
    reference: string
    team_id: number
    kind: string
    integration_id: string | null
    config: Record<string, unknown>
    errors: string
    created_at: string
    created_by_id: number | null
    auth_type: string
    display_name: string
    is_source_row: boolean
    version: number
    /** The Django `row_version` of the row that the mirror copied. Older service versions leave it out. */
    source_version?: number | null
}

export type CredentialsServiceResolvedRecord = {
    record: CredentialsServiceRecord
    /** The service never returns `refresh_token`, nor the `client_secret` of an OAuth row. */
    credentials: Record<string, unknown>
    expires_at: string | null
}

/**
 * Why a request failed. By status: 401 `unauthorized`, 403 `forbidden`, 404 `not_found`, 409 and 412
 * `conflict`, 400, 413 and 422 `invalid_request`, 429 `rate_limited`, 5xx `unavailable`, any other
 * `unexpected_status`. The service answers a replayed `jti` with a bare 401, so a replay is `unauthorized`.
 * `bad_response` is a 2xx answer the client does not accept, and its `code` says why.
 */
export type CredentialsServiceErrorKind =
    | 'not_configured'
    | 'unauthorized'
    | 'forbidden'
    | 'not_found'
    | 'conflict'
    | 'invalid_request'
    | 'rate_limited'
    | 'unavailable'
    | 'timeout'
    | 'network_error'
    | 'bad_response'
    | 'response_too_large'
    | 'unexpected_status'

export type CredentialsServiceError = {
    kind: CredentialsServiceErrorKind
    status: number | null
    /**
     * The service `error.code`. For `not_configured`: `insecure_url`, or the reason the key did not load.
     */
    code: string | null
}

export type CredentialsServiceResolveResult =
    | {
          ok: true
          records: Record<IntegrationReference, CredentialsServiceResolvedRecord>
          missing: IntegrationReference[]
          errors: Record<IntegrationReference, { code: string }>
      }
    | { ok: false; error: CredentialsServiceError }

type SigningKeyState = { key: KeyObject } | { error: 'unreadable' | 'not_ed25519' }

type BadResponseCode = 'not_json' | 'bad_shape' | 'incomplete' | 'unexpected_ref' | 'wrong_team' | 'wrong_ref'

type Exchange = { status: number; body: unknown } | { status: number; bodyError: 'not_json' | 'too_large' }

function base64UrlJson(value: unknown): string {
    return Buffer.from(JSON.stringify(value)).toString('base64url')
}

function serviceErrorCode(body: unknown): string | null {
    if (typeof body !== 'object' || body === null) {
        return null
    }
    const error = (body as { error?: unknown }).error
    if (typeof error !== 'object' || error === null) {
        return null
    }
    const code = (error as { code?: unknown }).code
    return typeof code === 'string' && SERVICE_ERROR_CODES.has(code) ? code : null
}

/**
 * The resolve response holds decrypted credentials. The service serves plain HTTP inside the cluster,
 * so production accepts `http:` only for a cluster-local service host, and `https:` for any host.
 */
export function isAllowedServiceUrl(url: string, production: boolean): boolean {
    let parsed: URL
    try {
        parsed = new URL(url)
    } catch {
        return false
    }
    // The client appends the route to the path, so a query, a fragment or credentials in the URL would
    // send the request somewhere else.
    if (parsed.username || parsed.password || parsed.search || parsed.hash) {
        return false
    }
    if (parsed.protocol === 'https:') {
        return true
    }
    if (parsed.protocol !== 'http:') {
        return false
    }
    return !production || parsed.hostname.endsWith('.svc.cluster.local')
}

function resolveUrl(baseUrl: string): string {
    const base = new URL(baseUrl)
    return `${base.origin}${base.pathname.replace(/\/+$/, '')}${RESOLVE_PATH}`
}

export function errorKindForStatus(status: number): CredentialsServiceErrorKind {
    if (status === 401) {
        return 'unauthorized'
    }
    if (status === 403) {
        return 'forbidden'
    }
    if (status === 404) {
        return 'not_found'
    }
    if (status === 409 || status === 412) {
        return 'conflict'
    }
    if (status === 400 || status === 413 || status === 422) {
        return 'invalid_request'
    }
    if (status === 429) {
        return 'rate_limited'
    }
    if (status >= 500 && status <= 599) {
        return 'unavailable'
    }
    return 'unexpected_status'
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/** A legacy id ref must fit the safe-integer range, because the service refuses the whole batch otherwise. */
function isServiceRef(ref: string): boolean {
    return toIntegrationReference(ref) === ref && (!/^[0-9]+$/.test(ref) || legacyIdOfReference(ref) !== null)
}

const isNullableString = (value: unknown): boolean => value === null || typeof value === 'string'
const isNullableInteger = (value: unknown): boolean => value === null || Number.isSafeInteger(value)

/** The fields that `CredentialsServiceRecord` promises, other than the ids that `recordMatchesRef` checks. */
function hasRecordFields(resolved: Record<string, unknown>, record: Record<string, unknown>): boolean {
    return (
        isNullableString(resolved.expires_at) &&
        typeof record.kind === 'string' &&
        isNullableString(record.integration_id) &&
        isPlainObject(record.config) &&
        typeof record.errors === 'string' &&
        typeof record.created_at === 'string' &&
        isNullableInteger(record.created_by_id) &&
        typeof record.auth_type === 'string' &&
        typeof record.display_name === 'string' &&
        typeof record.is_source_row === 'boolean' &&
        Number.isSafeInteger(record.version) &&
        (record.source_version === undefined || isNullableInteger(record.source_version))
    )
}

function recordMatchesRef(record: Record<string, unknown>, ref: string): boolean {
    const { id, legacy_id: legacyId, reference } = record
    if (typeof id !== 'string' || !UUID_PATTERN.test(id)) {
        return false
    }
    if (legacyId !== null && !(Number.isSafeInteger(legacyId) && (legacyId as number) >= 0)) {
        return false
    }
    const legacyRef = legacyId === null ? null : String(legacyId)
    // The service derives `reference` from the ids, so a record whose ids disagree with it is refused.
    if (reference !== (legacyRef ?? id)) {
        return false
    }
    // A mirrored row has a legacy id and a UUID, and the caller can ask for it by either one.
    return ref === id || ref === legacyRef
}

/**
 * Checks the body against the request. The service scopes every query by the token owner, so a
 * failed check means a bug or a fault between the client and the service. The caller then falls back.
 */
function parseResolveBody(
    body: unknown,
    teamId: number,
    requested: readonly string[]
): CredentialsServiceResolveResult | BadResponseCode {
    if (!isPlainObject(body) || !isPlainObject(body.records) || !isPlainObject(body.errors)) {
        return 'bad_shape'
    }
    if (!Array.isArray(body.missing) || !body.missing.every((ref) => typeof ref === 'string')) {
        return 'bad_shape'
    }
    const outcomes = [...Object.keys(body.records), ...body.missing, ...Object.keys(body.errors)]
    const requestedSet = new Set(requested)
    if (outcomes.some((ref) => !requestedSet.has(ref))) {
        return 'unexpected_ref'
    }
    if (outcomes.length !== requested.length || new Set(outcomes).size !== requested.length) {
        return 'incomplete'
    }
    for (const [ref, resolved] of Object.entries(body.records)) {
        if (
            !isPlainObject(resolved) ||
            !isPlainObject(resolved.record) ||
            !isPlainObject(resolved.credentials) ||
            !hasRecordFields(resolved, resolved.record)
        ) {
            return 'bad_shape'
        }
        if (resolved.record.team_id !== teamId) {
            return 'wrong_team'
        }
        if (!recordMatchesRef(resolved.record, ref)) {
            return 'wrong_ref'
        }
    }
    const errors: Record<IntegrationReference, { code: string }> = {}
    for (const [ref, error] of Object.entries(body.errors)) {
        const code = isPlainObject(error) && error.code === 'unreadable_secret' ? error.code : 'unknown'
        errors[ref] = { code }
    }
    return {
        ok: true,
        records: body.records as Record<IntegrationReference, CredentialsServiceResolvedRecord>,
        missing: body.missing as IntegrationReference[],
        errors,
    }
}

function isTimeoutError(error: unknown): boolean {
    const name = (error as { name?: unknown })?.name
    return name === 'TimeoutError' || name === 'AbortError'
}

/**
 * The service decides the deployment from the public key that verifies the token, and its policy
 * allows only `resolve` for the CDP and ingestion deployments. A failed request returns a typed
 * error, so a caller can count the outcome and fall back to Postgres.
 */
export class CredentialsServiceClient {
    private signingKey: Promise<SigningKeyState> | null = null
    private signingKeyFailedAt: number | null = null

    constructor(
        private readonly config: CredentialsServiceClientConfig,
        private readonly caller: string = CREDENTIALS_SERVICE_DEFAULT_CALLER,
        private readonly production: boolean = isProdEnv()
    ) {}

    public isConfigured(): boolean {
        return this.hasSettings() && this.hasAllowedUrl()
    }

    private hasSettings(): boolean {
        return !!this.config.CREDENTIALS_SERVICE_URL && !!this.config.CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH
    }

    private hasAllowedUrl(): boolean {
        return isAllowedServiceUrl(this.config.CREDENTIALS_SERVICE_URL, this.production)
    }

    /**
     * One request, no retry. A ref of another team comes back in `missing`. Throws a RangeError for
     * more than `CREDENTIALS_SERVICE_MAX_REFS` distinct refs, a ref the service would refuse, or a bad
     * `teamId`. It does not split a batch, so one call is always one request and one token.
     */
    public async resolve(
        teamId: number,
        refs: readonly IntegrationReference[]
    ): Promise<CredentialsServiceResolveResult> {
        if (!Number.isSafeInteger(teamId) || teamId <= 0) {
            throw new RangeError('teamId must be a positive integer')
        }
        if (!refs.every(isServiceRef)) {
            throw new RangeError('every reference must be canonical')
        }
        const uniqueRefs = [...new Set(refs)].sort()
        if (uniqueRefs.length > CREDENTIALS_SERVICE_MAX_REFS) {
            throw new RangeError(`resolve takes at most ${CREDENTIALS_SERVICE_MAX_REFS} references per call`)
        }
        if (uniqueRefs.length === 0) {
            return { ok: true, records: {}, missing: [], errors: {} }
        }
        if (!this.hasSettings()) {
            return this.fail({ kind: 'not_configured', status: null, code: null }, uniqueRefs.length)
        }
        if (!this.hasAllowedUrl()) {
            return this.fail({ kind: 'not_configured', status: null, code: 'insecure_url' }, uniqueRefs.length)
        }
        const signing = await this.loadSigningKey()
        if ('error' in signing) {
            return this.fail({ kind: 'not_configured', status: null, code: signing.error }, uniqueRefs.length)
        }

        const token = this.mintToken(signing.key, teamId, uniqueRefs)
        const url = resolveUrl(this.config.CREDENTIALS_SERVICE_URL)
        let exchange: Exchange
        try {
            exchange = await this.exchangeWithTimeout(url, token, uniqueRefs)
        } catch (error) {
            const kind = isTimeoutError(error) ? 'timeout' : 'network_error'
            return this.fail({ kind, status: null, code: null }, uniqueRefs.length)
        }
        const { status } = exchange
        if ('bodyError' in exchange && exchange.bodyError === 'too_large') {
            return this.fail({ kind: 'response_too_large', status, code: null }, uniqueRefs.length)
        }

        if (status >= 200 && status < 300) {
            const parsed = 'body' in exchange ? parseResolveBody(exchange.body, teamId, uniqueRefs) : 'not_json'
            if (typeof parsed === 'string') {
                return this.fail({ kind: 'bad_response', status, code: parsed }, uniqueRefs.length)
            }
            return parsed
        }
        // A proxy in front of the service can answer with a body that is not JSON. Then `code` is null.
        const code = 'body' in exchange ? serviceErrorCode(exchange.body) : null
        return this.fail({ kind: errorKindForStatus(status), status, code }, uniqueRefs.length)
    }

    private fail(error: CredentialsServiceError, refCount: number): CredentialsServiceResolveResult {
        logger.warn('[CredentialsServiceClient]', 'resolve failed', {
            kind: error.kind,
            status: error.status,
            code: error.code,
            refCount,
        })
        return { ok: false, error }
    }

    private mintToken(key: KeyObject, teamId: number, refs: readonly string[]): string {
        const issuedAt = Math.floor(Date.now() / 1000)
        const header = { alg: CREDENTIALS_SERVICE_TOKEN_ALGORITHM, typ: 'JWT' }
        const claims = {
            aud: CREDENTIALS_SERVICE_INTEGRATIONS_AUDIENCE,
            iat: issuedAt,
            exp: issuedAt + CREDENTIALS_SERVICE_TOKEN_LIFETIME_SECONDS,
            // The service accepts each jti once, so every request needs a new one.
            jti: randomUUID().replace(/-/g, ''),
            ops: ['resolve'],
            caller: this.caller,
            owner: { type: 'team', id: teamId },
            // The service allows a ref in the body only when the token names it too.
            refs,
        }
        const signingInput = `${base64UrlJson(header)}.${base64UrlJson(claims)}`
        const signature = sign(null, Buffer.from(signingInput), key).toString('base64url')
        return `${signingInput}.${signature}`
    }

    /** Sends the request and reads the body under one deadline, so a stalled body is a timeout too. */
    private async exchangeWithTimeout(url: string, token: string, refs: readonly string[]): Promise<Exchange> {
        const exchange = this.exchange(url, token, refs)
        let timer: NodeJS.Timeout | undefined
        const timeout = new Promise<never>((_, reject) => {
            timer = setTimeout(() => {
                const error = new Error('credentials service request timed out')
                error.name = 'TimeoutError'
                reject(error)
            }, CREDENTIALS_SERVICE_REQUEST_TIMEOUT_MS)
        })
        try {
            return await Promise.race([exchange, timeout])
        } catch (error) {
            // The fetch aborts its own socket at the same deadline. This only stops an unhandled rejection.
            exchange.catch(() => undefined)
            throw error
        } finally {
            clearTimeout(timer)
        }
    }

    private async exchange(url: string, token: string, refs: readonly string[]): Promise<Exchange> {
        const response = await internalFetch(url, {
            method: 'POST',
            headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
            body: JSON.stringify({ refs }),
            // This aborts the socket, also during the body read.
            timeoutMs: CREDENTIALS_SERVICE_REQUEST_TIMEOUT_MS,
            maxResponseBytes: CREDENTIALS_SERVICE_MAX_RESPONSE_BYTES,
        })
        try {
            return { status: response.status, body: await response.json() }
        } catch (error) {
            if (isTimeoutError(error)) {
                throw error
            }
            // Matched by name, because the request module is often replaced in tests.
            const tooLarge = (error as { name?: unknown })?.name === 'ResponseTooLargeError'
            return { status: response.status, bodyError: tooLarge ? 'too_large' : 'not_json' }
        }
    }

    /**
     * Keeps a loaded key for the process, so a rotation must keep the old public key on the service
     * until every caller has restarted. A failed read is tried again, so a late mount recovers.
     */
    private async loadSigningKey(): Promise<SigningKeyState> {
        if (
            this.signingKey === null ||
            (this.signingKeyFailedAt !== null &&
                Date.now() - this.signingKeyFailedAt >= CREDENTIALS_SERVICE_KEY_RETRY_MS)
        ) {
            this.signingKeyFailedAt = null
            this.signingKey = readSigningKey(this.config.CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH)
        }
        const state = await this.signingKey
        if ('error' in state && this.signingKeyFailedAt === null) {
            this.signingKeyFailedAt = Date.now()
        }
        return state
    }
}

async function readSigningKey(path: string): Promise<SigningKeyState> {
    let key: KeyObject
    try {
        key = createPrivateKey(await readFile(path))
    } catch {
        // The error text of a failed parse can quote the file, so it is not logged.
        return { error: 'unreadable' }
    }
    return key.asymmetricKeyType === 'ed25519' ? { key } : { error: 'not_ed25519' }
}
