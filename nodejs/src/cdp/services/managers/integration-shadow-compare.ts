import { createHmac } from 'node:crypto'

import { IntegrationReference } from '~/cdp/utils/integration-reference'

import { CredentialsServiceErrorKind, CredentialsServiceResolveResult } from './credentials-service-client'

export const SHADOW_READ_OUTCOMES = [
    'match',
    'mismatch',
    'missing_in_service',
    'extra_in_service',
    'service_behind',
    'service_ahead',
    'unreadable',
    'excluded_lossy_number',
    'forbidden',
    'unavailable',
    'dual_write_off',
    'skipped_large',
    'error',
    'hidden_keys',
] as const

export type ShadowReadOutcome = (typeof SHADOW_READ_OUTCOMES)[number]

const OUTCOME_SET: ReadonlySet<string> = new Set(SHADOW_READ_OUTCOMES)

export function toShadowReadOutcome(value: string, strict: boolean): ShadowReadOutcome {
    if (OUTCOME_SET.has(value)) {
        return value as ShadowReadOutcome
    }
    if (strict) {
        throw new Error(`unknown shadow read outcome: ${value}`)
    }
    return 'error'
}

const UNREADABLE_SECRET_CODE = 'unreadable_secret'
// `resolve` never returns these keys, so their absence on the service side is expected.
const ALWAYS_HIDDEN_KEYS: ReadonlySet<string> = new Set(['refresh_token'])
const OAUTH_HIDDEN_KEYS: ReadonlySet<string> = new Set(['refresh_token', 'client_secret'])
const OAUTH_AUTH_TYPE = 'oauth'
const TOKEN_AUTH_TYPE = 'token'
const CREDENTIALS_AUTH_TYPE = 'credentials'
// The default of every kind in posthog/integrations/catalogue.py. Postgres stores only overrides.
// Warehouse source kinds register their defaults at Django startup, so Node cannot derive them and
// leaves their auth type unknown.
const CATALOGUE_AUTH_DEFAULTS: ReadonlyMap<string, string> = new Map([
    ...[
        'apple-ads',
        'bing-ads',
        'clickup',
        'github',
        'google-admob',
        'google-ads',
        'google-analytics',
        'google-calendar',
        'google-search-console',
        'google-sheets',
        'helpscout',
        'hubspot',
        'instagram',
        'intercom',
        'jira',
        'linear',
        'linkedin-ads',
        'meta-ads',
        'pardot',
        'pinterest-ads',
        'posthog',
        'reddit-ads',
        'resend',
        'salesforce',
        'slack',
        'slack-posthog-code',
        'snapchat',
        'stripe',
        'tiktok-ads',
        'twitter-ads',
        'vercel',
        'youtube-analytics',
    ].map((kind): [string, string] => [kind, OAUTH_AUTH_TYPE]),
    ...['anthropic', 'customerio-app', 'customerio-track', 'customerio-webhook', 'gitlab', 'twilio'].map(
        (kind): [string, string] => [kind, TOKEN_AUTH_TYPE]
    ),
    ...[
        'apns',
        'aws-redshift',
        'aws-s3',
        'aws-warehouse-sources',
        'azure-blob',
        'databricks',
        'email',
        'email_sandbox',
        'firebase',
        'google-cloud-service-account',
        'google-cloud-storage',
        'google-pubsub',
        'motherduck',
        'notion',
        'postgresql',
        's3-compatible',
        'snowflake',
    ].map((kind): [string, string] => [kind, CREDENTIALS_AUTH_TYPE]),
])

/** The data of one Postgres row that the compare reads. Optional fields are compared only when set. */
export type PostgresShadowRow = {
    reference: IntegrationReference
    legacyId: number | null
    teamId: number
    kind: string
    config: Record<string, unknown>
    /** The decrypted `sensitive_config`. */
    secrets: Record<string, unknown>
    /** True when a field of `sensitive_config` did not decrypt. */
    unreadable: boolean
    rowVersion?: number | null
    createdById?: number | null
    displayName?: string | null
    authType?: string | null
    createdAt?: string | Date | null
}

export type ShadowComparison = {
    reference: IntegrationReference
    legacyId: number | null
    kind: string
    outcome: ShadowReadOutcome
    /** Names of the fields or keys that differ. Never a value. */
    differingFields: string[]
}

type ResolveSuccess = Extract<CredentialsServiceResolveResult, { ok: true }>
type ServiceRecord = ResolveSuccess['records'][string]

export function outcomeForErrorKind(kind: CredentialsServiceErrorKind): ShadowReadOutcome {
    switch (kind) {
        case 'forbidden':
            return 'forbidden'
        case 'unavailable':
        case 'timeout':
        case 'network_error':
        case 'rate_limited':
            return 'unavailable'
        default:
            return 'error'
    }
}

/**
 * True when the value holds an integer outside the safe range of a double. JSON.parse has already
 * rounded such a number, so its digest cannot match the exact value that Django and the service hold.
 */
export function hasLossyNumber(value: unknown): boolean {
    if (typeof value === 'number') {
        return Number.isInteger(value) && !Number.isSafeInteger(value)
    }
    if (Array.isArray(value)) {
        return value.some(hasLossyNumber)
    }
    if (typeof value === 'object' && value !== null) {
        return Object.values(value).some(hasLossyNumber)
    }
    return false
}

/**
 * JSON with object keys sorted at every level and no whitespace, as `canonicalJson` in
 * services/credentials-service/src/crypto/canonical.ts. That package is not importable from here.
 */
export function canonicalJson(value: unknown): string {
    if (value === null || typeof value === 'string' || typeof value === 'boolean') {
        return JSON.stringify(value)
    }
    if (typeof value === 'number') {
        if (!Number.isFinite(value)) {
            throw new TypeError('canonical JSON cannot encode a non-finite number')
        }
        return JSON.stringify(value)
    }
    if (Array.isArray(value)) {
        const items: string[] = []
        for (let i = 0; i < value.length; i++) {
            if (!(i in value)) {
                throw new TypeError('canonical JSON cannot encode a sparse array')
            }
            items.push(canonicalJson(value[i]))
        }
        return `[${items.join(',')}]`
    }
    if (typeof value === 'object' && Object.getPrototypeOf(value) === Object.prototype) {
        const object = value as Record<string, unknown>
        const keys = Object.keys(object).sort()
        return `{${keys.map((key) => `${JSON.stringify(key)}:${canonicalJson(object[key])}`).join(',')}}`
    }
    throw new TypeError(`canonical JSON cannot encode a value of type ${typeof value}`)
}

function digest(salt: Buffer, value: unknown): Buffer {
    return createHmac('sha256', salt).update(canonicalJson(value), 'utf8').digest()
}

function hasOwn(object: Record<string, unknown>, key: string): boolean {
    return Object.prototype.hasOwnProperty.call(object, key)
}

function sameInstant(postgres: string | Date, service: string): boolean {
    // Date keeps milliseconds, so both sides are truncated to the precision the service stores.
    const left = postgres instanceof Date ? postgres.getTime() : Date.parse(postgres)
    const right = Date.parse(service)
    return Number.isFinite(left) && Number.isFinite(right) && left === right
}

function postgresAuthType(row: PostgresShadowRow): string | null | undefined {
    if (row.authType !== undefined) {
        return row.authType
    }
    const stored = row.config.auth_type
    if (stored == null) {
        return CATALOGUE_AUTH_DEFAULTS.get(row.kind)
    }
    return typeof stored === 'string' ? stored : undefined
}

function metadataDifferences(
    row: PostgresShadowRow,
    service: ServiceRecord['record'],
    authType: string | null | undefined
): string[] {
    const fields: string[] = []
    if (service.team_id !== row.teamId) {
        fields.push('team_id')
    }
    if (service.kind !== row.kind) {
        fields.push('kind')
    }
    if (service.is_source_row !== hasOwn(row.config, 'warehouse_source_type')) {
        fields.push('is_source_row')
    }
    if (row.createdById !== undefined && service.created_by_id !== row.createdById) {
        fields.push('created_by_id')
    }
    if (row.displayName !== undefined && service.display_name !== row.displayName) {
        fields.push('display_name')
    }
    if (authType !== undefined && service.auth_type !== authType) {
        fields.push('auth_type')
    }
    if (row.createdAt !== undefined) {
        const same =
            row.createdAt === null
                ? service.created_at === null
                : typeof service.created_at === 'string' && sameInstant(row.createdAt, service.created_at)
        if (!same) {
            fields.push('created_at')
        }
    }
    return fields
}

function changedKeys(salt: Buffer, left: Record<string, unknown>, right: Record<string, unknown>): string[] {
    const keys = new Set([...Object.keys(left), ...Object.keys(right)])
    return [...keys]
        .filter(
            (key) =>
                !hasOwn(left, key) || !hasOwn(right, key) || !digest(salt, left[key]).equals(digest(salt, right[key]))
        )
        .sort()
}

type ContentResult = { mismatched: string[]; hidden: string[] }

function forbiddenKeys(service: ServiceRecord): ReadonlySet<string> {
    return service.record.auth_type === OAUTH_AUTH_TYPE ? OAUTH_HIDDEN_KEYS : ALWAYS_HIDDEN_KEYS
}

function returnedForbiddenKeys(service: ServiceRecord): string[] {
    const forbidden = forbiddenKeys(service)
    return Object.keys(service.credentials ?? {})
        .filter((key) => forbidden.has(key))
        .sort()
        .map((key) => `sensitive_config.${key}`)
}

function contentDifferences(
    salt: Buffer,
    row: PostgresShadowRow,
    service: ServiceRecord,
    authType: string | null | undefined
): ContentResult {
    const mismatched = changedKeys(salt, row.config, service.record.config ?? {}).map((key) => `config.${key}`)

    const expectedHidden = authType === OAUTH_AUTH_TYPE ? OAUTH_HIDDEN_KEYS : ALWAYS_HIDDEN_KEYS
    const forbidden = forbiddenKeys(service)
    const credentials = service.credentials ?? {}
    const hidden: string[] = []
    for (const key of Object.keys(credentials).sort()) {
        if (
            forbidden.has(key) ||
            !hasOwn(row.secrets, key) ||
            !digest(salt, row.secrets[key]).equals(digest(salt, credentials[key]))
        ) {
            mismatched.push(`sensitive_config.${key}`)
        }
    }
    for (const key of Object.keys(row.secrets).sort()) {
        if (!hasOwn(credentials, key) && !expectedHidden.has(key)) {
            hidden.push(`sensitive_config.${key}`)
        }
    }
    return { mismatched, hidden }
}

function compareOne(salt: Buffer, row: PostgresShadowRow, result: ResolveSuccess): ShadowComparison {
    const base = { reference: row.reference, legacyId: row.legacyId, kind: row.kind }
    const serviceError = result.errors[row.reference]
    const service = result.records[row.reference]

    if (serviceError) {
        if (serviceError.code !== UNREADABLE_SECRET_CODE) {
            return { ...base, outcome: 'error', differingFields: [] }
        }
        return row.unreadable
            ? { ...base, outcome: 'unreadable', differingFields: [] }
            : { ...base, outcome: 'mismatch', differingFields: ['unreadable'] }
    }
    if (!service) {
        return { ...base, outcome: 'missing_in_service', differingFields: [] }
    }

    const leaked = returnedForbiddenKeys(service)
    if (leaked.length > 0) {
        return { ...base, outcome: 'mismatch', differingFields: leaked }
    }

    const sourceVersion = service.record.source_version
    if (
        typeof sourceVersion === 'number' &&
        Number.isSafeInteger(sourceVersion) &&
        typeof row.rowVersion === 'number'
    ) {
        if (sourceVersion < row.rowVersion) {
            return { ...base, outcome: 'service_behind', differingFields: [] }
        }
        if (sourceVersion > row.rowVersion) {
            return { ...base, outcome: 'service_ahead', differingFields: [] }
        }
    }

    if (row.unreadable) {
        return { ...base, outcome: 'mismatch', differingFields: ['unreadable'] }
    }

    const authType = postgresAuthType(row)
    const metadata = metadataDifferences(row, service.record, authType)
    if (metadata.length > 0) {
        return { ...base, outcome: 'mismatch', differingFields: metadata }
    }

    const { mismatched, hidden } = contentDifferences(salt, row, service, authType)
    if (mismatched.length > 0) {
        return { ...base, outcome: 'mismatch', differingFields: mismatched }
    }
    if (hidden.length > 0) {
        return { ...base, outcome: 'hidden_keys', differingFields: hidden }
    }
    return { ...base, outcome: 'match', differingFields: [] }
}

/**
 * Compares the rows that Postgres loaded for one team with one successful `resolve` answer. `salt`
 * keys every digest of this compare and must be new random bytes for each call.
 */
export function compareResolved(
    rows: readonly PostgresShadowRow[],
    result: ResolveSuccess,
    salt: Buffer
): ShadowComparison[] {
    if (salt.length === 0) {
        throw new TypeError('the compare salt must not be empty')
    }
    const comparisons: ShadowComparison[] = []
    const requested = new Set<IntegrationReference>()
    for (const row of rows) {
        requested.add(row.reference)
        let comparison: ShadowComparison
        try {
            comparison = compareOne(salt, row, result)
        } catch {
            comparison = {
                reference: row.reference,
                legacyId: row.legacyId,
                kind: row.kind,
                outcome: 'error',
                differingFields: [],
            }
        }
        comparisons.push(comparison)
    }
    for (const [reference, service] of Object.entries(result.records)) {
        if (!requested.has(reference)) {
            comparisons.push({
                reference,
                legacyId: service.record?.legacy_id ?? null,
                kind: service.record?.kind,
                outcome: 'extra_in_service',
                differingFields: [],
            })
        }
    }
    return comparisons
}
