import { KeyObject, createPrivateKey, randomUUID, sign } from 'node:crypto'
import { readFile } from 'node:fs/promises'

import type { CommonConfig } from '~/common/config'
import { logger } from '~/common/utils/logger'
import { FetchResponse, internalFetch } from '~/common/utils/request'

import { IntegrationReference, toIntegrationReference } from '../../utils/integration-reference'

// These values match what the credentials service verifies (services/credentials-service/src/auth/
// integrations.ts) and what the Django signer sends (posthog/integrations/backend/service_transport.py).
export const CREDENTIALS_SERVICE_INTEGRATIONS_AUDIENCE = 'posthog:credentials_service:integrations'
export const CREDENTIALS_SERVICE_TOKEN_ALGORITHM = 'EdDSA'
// The service rejects a token that lives longer than 60 seconds.
export const CREDENTIALS_SERVICE_TOKEN_LIFETIME_SECONDS = 60
// The service refuses a `refs` claim or a `refs` body with more items than this.
export const CREDENTIALS_SERVICE_MAX_REFS = 200
export const CREDENTIALS_SERVICE_REQUEST_TIMEOUT_MS = 2000
// The same name as `CredentialsCaller.CDP` in Django. The service writes it to the audit log only.
export const CREDENTIALS_SERVICE_DEFAULT_CALLER = 'cdp'

const RESOLVE_PATH = '/v1/integrations/resolve'
// A code that the service sent, as the `code` label of a log line. Anything else is dropped.
const SERVICE_ERROR_CODE_PATTERN = /^[a-z_]{1,64}$/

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
    /** The secrets that `resolve` exposes. The service never returns `refresh_token`, nor `client_secret` of an OAuth row. */
    credentials: Record<string, unknown>
    expires_at: string | null
}

/**
 * Why a request failed. The service sends a replayed `jti` as a 401 with no detail, so a replay is
 * `unauthorized` and no status maps to a `replayed` kind.
 */
export type CredentialsServiceErrorKind =
    /** The client has no URL or no usable signing key. */
    | 'not_configured'
    /** 401: the service rejected the token (bad signature, expired, replayed, unknown deployment). */
    | 'unauthorized'
    /** 403: the token is valid, but the policy of this deployment does not allow the op, kind or ref. */
    | 'forbidden'
    /** 404 */
    | 'not_found'
    /** 409 or 412 */
    | 'conflict'
    /** 400, 413 or 422: the service refused the request body. */
    | 'invalid_request'
    /** 429 */
    | 'rate_limited'
    /** 5xx: the service failed, or could not reach its key service. */
    | 'unavailable'
    /** No answer within the request timeout. */
    | 'timeout'
    /** The connection failed before an answer. */
    | 'network_error'
    /** A 2xx answer that is not the JSON shape of the route. */
    | 'bad_response'
    /** Any other status. */
    | 'unexpected_status'

export type CredentialsServiceError = {
    kind: CredentialsServiceErrorKind
    /** The HTTP status, or null when no answer came. */
    status: number | null
    /**
     * The `error.code` of the service body, for example `forbidden_kind`, when the body has one.
     * For `not_configured`, the reason the signing key did not load: `unreadable` or `not_ed25519`.
     */
    code: string | null
}

export type CredentialsServiceResolveResult =
    | {
          ok: true
          /** Keyed by the requested reference. */
          records: Record<IntegrationReference, CredentialsServiceResolvedRecord>
          /** References that have no row the token can see. */
          missing: IntegrationReference[]
          /** References whose row exists but whose secret the service cannot return, with the service code. */
          errors: Record<IntegrationReference, { code: string }>
      }
    | { ok: false; error: CredentialsServiceError }

type SigningKeyState = { key: KeyObject } | { error: 'unreadable' | 'not_ed25519' }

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
    return typeof code === 'string' && SERVICE_ERROR_CODE_PATTERN.test(code) ? code : null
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

function parseResolveBody(body: unknown): CredentialsServiceResolveResult | null {
    if (!isPlainObject(body) || !isPlainObject(body.records) || !isPlainObject(body.errors)) {
        return null
    }
    if (!Array.isArray(body.missing) || !body.missing.every((ref) => typeof ref === 'string')) {
        return null
    }
    for (const resolved of Object.values(body.records)) {
        if (!isPlainObject(resolved) || !isPlainObject(resolved.record) || !isPlainObject(resolved.credentials)) {
            return null
        }
    }
    const errors: Record<IntegrationReference, { code: string }> = {}
    for (const [ref, error] of Object.entries(body.errors)) {
        const code = isPlainObject(error) && typeof error.code === 'string' ? error.code : 'unknown'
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
 * Calls `POST /v1/integrations/resolve` on the credentials service with an EdDSA token signed by
 * the private key of this deployment. The service decides the deployment from the key that
 * verifies the token, and its policy allows only `resolve` for the CDP and ingestion deployments.
 *
 * `resolve` never throws for a failed request. It returns a typed error, so a caller can count the
 * outcome and fall back. It throws only for a call that breaks its contract (see `resolve`).
 */
export class CredentialsServiceClient {
    private signingKey: Promise<SigningKeyState> | null = null

    constructor(
        private readonly config: CredentialsServiceClientConfig,
        private readonly caller: string = CREDENTIALS_SERVICE_DEFAULT_CALLER
    ) {}

    /** False when the URL or the key path is not set. The caller then keeps the Postgres source. */
    public isConfigured(): boolean {
        return !!this.config.CREDENTIALS_SERVICE_URL && !!this.config.CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH
    }

    /**
     * Resolves the references of one team in one request, with no retry. The service checks that
     * each row belongs to `teamId`, so a reference of another team comes back in `missing`.
     *
     * Throws a RangeError for more than `CREDENTIALS_SERVICE_MAX_REFS` distinct references, for a
     * reference that is not canonical, and for a `teamId` that is not a positive integer. The client
     * does not split a large batch, so that one call is always one request and one token.
     */
    public async resolve(
        teamId: number,
        refs: readonly IntegrationReference[]
    ): Promise<CredentialsServiceResolveResult> {
        if (!Number.isSafeInteger(teamId) || teamId <= 0) {
            throw new RangeError('teamId must be a positive integer')
        }
        if (refs.some((ref) => toIntegrationReference(ref) !== ref)) {
            throw new RangeError('every reference must be canonical')
        }
        const uniqueRefs = [...new Set(refs)].sort()
        if (uniqueRefs.length > CREDENTIALS_SERVICE_MAX_REFS) {
            throw new RangeError(`resolve takes at most ${CREDENTIALS_SERVICE_MAX_REFS} references per call`)
        }
        if (uniqueRefs.length === 0) {
            return { ok: true, records: {}, missing: [], errors: {} }
        }
        if (!this.isConfigured()) {
            return this.fail({ kind: 'not_configured', status: null, code: null }, uniqueRefs.length)
        }
        const signing = await this.loadSigningKey()
        if ('error' in signing) {
            return this.fail({ kind: 'not_configured', status: null, code: signing.error }, uniqueRefs.length)
        }

        const token = this.mintToken(signing.key, teamId, uniqueRefs)
        const url = `${this.config.CREDENTIALS_SERVICE_URL.replace(/\/+$/, '')}${RESOLVE_PATH}`
        let response: FetchResponse
        try {
            response = await this.fetchWithTimeout(url, token, uniqueRefs)
        } catch (error) {
            const kind = isTimeoutError(error) ? 'timeout' : 'network_error'
            return this.fail({ kind, status: null, code: null }, uniqueRefs.length)
        }

        if (response.status >= 200 && response.status < 300) {
            let body: unknown
            try {
                body = await response.json()
            } catch {
                return this.fail({ kind: 'bad_response', status: response.status, code: null }, uniqueRefs.length)
            }
            return (
                parseResolveBody(body) ??
                this.fail({ kind: 'bad_response', status: response.status, code: null }, uniqueRefs.length)
            )
        }

        let code: string | null = null
        try {
            code = serviceErrorCode(await response.json())
        } catch {
            // A proxy in front of the service can answer with a body that is not JSON.
        }
        return this.fail(
            { kind: errorKindForStatus(response.status), status: response.status, code },
            uniqueRefs.length
        )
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

    private async fetchWithTimeout(url: string, token: string, refs: readonly string[]): Promise<FetchResponse> {
        const request = internalFetch(url, {
            method: 'POST',
            headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
            body: JSON.stringify({ refs }),
            // This aborts the socket. The timer below gives the caller its answer at the same time.
            timeoutMs: CREDENTIALS_SERVICE_REQUEST_TIMEOUT_MS,
        })
        let timer: NodeJS.Timeout | undefined
        const timeout = new Promise<never>((_, reject) => {
            timer = setTimeout(() => {
                const error = new Error('credentials service request timed out')
                error.name = 'TimeoutError'
                reject(error)
            }, CREDENTIALS_SERVICE_REQUEST_TIMEOUT_MS)
        })
        try {
            return await Promise.race([request, timeout])
        } catch (error) {
            // A response that comes after the timeout still holds a socket until its body is read.
            void request.then((late) => late.dump()).catch(() => undefined)
            throw error
        } finally {
            clearTimeout(timer)
        }
    }

    /** Reads the key once per process. A failure stays cached, the same as a missing path. */
    private loadSigningKey(): Promise<SigningKeyState> {
        if (this.signingKey === null) {
            this.signingKey = readSigningKey(this.config.CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH)
        }
        return this.signingKey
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
