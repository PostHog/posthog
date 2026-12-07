// The `/v1/integrations/*` routes against a real Postgres in a container, with the local KMS.

import { PostgreSqlContainer, type StartedPostgreSqlContainer } from '@testcontainers/postgresql'
import type { Hono } from 'hono'
import { SignJWT } from 'jose'
import { type KeyObject, generateKeyPairSync, randomBytes } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { Pool } from 'pg'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest'

import { IntegrationKeyLoader } from '@/auth/integration-keys'
import { IntegrationVerifier, MAX_TOKEN_LIFETIME_SECONDS } from '@/auth/integrations'
import { JwtVerifier } from '@/auth/jwt'
import type { IntegrationOp } from '@/auth/policy'
import type { SigningKeyLoader } from '@/auth/registry'
import type { ReplayStore } from '@/auth/replay'
import { PostgresReplayStore } from '@/auth/replay-postgres'
import { INTEGRATIONS_AUDIENCE, type SigningKeys } from '@/auth/types'
import { Envelope } from '@/crypto/envelope'
import { LocalKms } from '@/crypto/local-kms'
import { type EncryptionContext, type Kms, KmsError } from '@/crypto/types'
import { deleteExpiredIdempotencyKeys } from '@/db/idempotency'
import { listIntegrations } from '@/db/integration-queries'
import { insertIntegration } from '@/db/integrations'
import { runMigrations } from '@/db/migrate'
import { createApp } from '@/http/app'
import { AuditQueue, insertAuditRows } from '@/integrations/audit'
import { MirrorService } from '@/integrations/mirror'
import { IntegrationsService } from '@/integrations/service'
import { logger } from '@/lib/logging'
import { register } from '@/metrics'

const WEB = 'posthog-web-django'
const WORKER = 'temporal-worker-data-warehouse'
const CDP = 'cdp-api'
const REVERSE_SYNC = 'posthog-integrations-reverse-sync'
const BATCH_EXPORTS = 'temporal-worker-batch-exports'
const TASKS_AGENT = 'temporal-worker-tasks-agent'
const CELERY = 'posthog-worker-django'
const DEPLOYMENTS = [WEB, WORKER, CDP, REVERSE_SYNC, BATCH_EXPORTS, TASKS_AGENT, CELERY]
const PAIRS: Record<string, { privateKey: KeyObject; publicKey: KeyObject }> = Object.fromEntries(
    DEPLOYMENTS.map((deployment) => [deployment, generateKeyPairSync('ed25519')])
)
const integrationLoader = new IntegrationKeyLoader('test')
integrationLoader.loadFrom(
    Object.fromEntries(
        DEPLOYMENTS.map((deployment) => [
            `${deployment}.pub`,
            PAIRS[deployment]!.publicKey.export({ type: 'spki', format: 'pem' }).toString(),
        ])
    )
)
const PLATFORM_KEYS: SigningKeys = { [WEB]: ['web-signing-key-fake'] }
const platformLoader = {
    entries: () => Object.entries(PLATFORM_KEYS),
    allowedSecrets: () => null,
} as unknown as SigningKeyLoader

const TEAM_A = 101
const TEAM_B = 202
const TEAM_C = 303
const REF_PATTERN = /^(0|[1-9][0-9]{0,18}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/

// Obviously fake values. The tests search every response and log line for them.
const ACCESS_TOKEN = 'fake-access-token-a1b2c3'
const REFRESH_TOKEN = 'fake-refresh-token-d4e5f6'
const CLIENT_SECRET = 'fake-client-secret-g7h8i9'
// Only resolve may return the access token. Nothing may ever return the other two.
const NEVER_RETURNED = [REFRESH_TOKEN, CLIENT_SECRET]

let container: StartedPostgreSqlContainer
let pool: Pool
let audit: AuditQueue
let app: Hono
let kms: Kms
const logLines: string[] = []
let jti = 0

interface TokenOptions {
    deployment?: string | undefined
    team?: number | null | undefined
    ops?: IntegrationOp[] | undefined
    kinds?: string[] | undefined
    refs?: string[] | undefined
    userId?: number | undefined
}

async function token(opts: TokenOptions = {}): Promise<string> {
    jti += 1
    const deployment = opts.deployment ?? WEB
    const claims: Record<string, unknown> = {
        jti: `e2e-token-${String(jti).padStart(10, '0')}`,
        ops: opts.ops ?? ['read'],
        caller: 'integrations-e2e',
    }
    if (opts.team !== null) {
        claims['owner'] = { type: 'team', id: opts.team ?? TEAM_A }
    }
    if (opts.kinds) {
        claims['kinds'] = opts.kinds
    }
    if (opts.refs) {
        claims['refs'] = opts.refs
    }
    if (opts.userId) {
        claims['user_id'] = opts.userId
    }
    const now = Math.floor(Date.now() / 1000)
    return new SignJWT(claims)
        .setProtectedHeader({ alg: 'EdDSA' })
        .setAudience(INTEGRATIONS_AUDIENCE)
        .setIssuedAt(now)
        .setExpirationTime(now + MAX_TOKEN_LIFETIME_SECONDS)
        .sign(PAIRS[deployment]!.privateKey)
}

interface CallOptions extends TokenOptions {
    body?: unknown
    headers?: Record<string, string>
    noToken?: boolean
    target?: Hono
}

interface CallResult {
    status: number
    json: any
    text: string
    headers: Headers
}

const responses: { path: string; text: string }[] = []

async function call(method: string, path: string, opts: CallOptions = {}): Promise<CallResult> {
    const headers: Record<string, string> = { ...opts.headers }
    if (!opts.noToken) {
        const route = path.split(/[/?]/)[1]
        const bodyRefs =
            typeof opts.body === 'object' && opts.body !== null && 'refs' in opts.body ? opts.body.refs : undefined
        const requestedRefs =
            route === 'batch-get' || route === 'resolve'
                ? bodyRefs
                : route && !['upsert', 'list-across-teams'].includes(route)
                  ? [route]
                  : undefined
        const refs =
            Array.isArray(requestedRefs) &&
            requestedRefs.length > 0 &&
            requestedRefs.length <= 200 &&
            requestedRefs.every((ref) => typeof ref === 'string' && REF_PATTERN.test(ref))
                ? (requestedRefs as string[])
                : route === 'batch-get' || route === 'resolve'
                  ? ['1']
                  : undefined
        const op: IntegrationOp =
            route === 'list-across-teams'
                ? 'list_across_teams'
                : route === 'batch-get'
                  ? 'read'
                  : route === 'resolve'
                    ? 'resolve'
                    : method === 'DELETE'
                      ? 'delete'
                      : method === 'GET'
                        ? 'read'
                        : 'write'
        headers['Authorization'] = `Bearer ${await token({ ...opts, ops: opts.ops ?? [op], refs: opts.refs ?? refs })}`
    }
    const init: RequestInit = { method, headers }
    if (opts.body !== undefined) {
        headers['Content-Type'] = 'application/json'
        init.body = typeof opts.body === 'string' ? opts.body : JSON.stringify(opts.body)
    }
    // The collection route is `/v1/integrations`, with no trailing slash.
    const route = path === '/' || path.startsWith('/?') ? path.slice(1) : path
    const res = await (opts.target ?? app).request(`/v1/integrations${route}`, init)
    const text = await res.text()
    responses.push({ path, text })
    let json: any = null
    try {
        json = text ? JSON.parse(text) : null
    } catch {
        json = { notJson: text }
    }
    return { status: res.status, json, text, headers: res.headers }
}

function newIntegration(overrides: Record<string, unknown> = {}): Record<string, unknown> {
    return {
        kind: 'hubspot',
        integration_id: 'portal-1',
        auth_type: 'oauth',
        config: { region: 'us', refreshed_at: 1_800_000_000, expires_in: 3600, display_name: 'Portal one' },
        sensitive_config: { access_token: ACCESS_TOKEN, refresh_token: REFRESH_TOKEN, client_secret: CLIENT_SECRET },
        ...overrides,
    }
}

async function create(overrides: Record<string, unknown> = {}, opts: CallOptions = {}): Promise<any> {
    const res = await call('POST', '/', { body: newIntegration(overrides), ...opts })
    expect(res.status).toBe(201)
    return res.json
}

function buildApp(
    kms: Kms,
    replay?: ReplayStore,
    changesSettleSeconds = 0,
    mirrorBeforeWrite?: (legacyId: number, attempt: number) => Promise<void>
): Hono {
    const verifier = replay
        ? new IntegrationVerifier(integrationLoader, { replay })
        : new IntegrationVerifier(integrationLoader)
    const envelope = new Envelope(kms)
    return createApp({
        verifier: new JwtVerifier(platformLoader),
        lifecycle: { ready: true, shuttingDown: false },
        secrets: () => null,
        integrations: {
            verifier,
            service: new IntegrationsService({ pool, envelope, audit, changesSettleSeconds }),
            mirror: new MirrorService({ pool, envelope, beforeWrite: mirrorBeforeWrite }),
        },
    })
}

async function auditRows(): Promise<
    { operation: string; outcome: string; owner_id: string; fields: string[]; details: Record<string, unknown> }[]
> {
    await audit.flush()
    const result = await pool.query(
        'SELECT operation, outcome, owner_id, fields, details FROM audit_log ORDER BY occurred_at'
    )
    return result.rows
}

beforeAll(async () => {
    container = await new PostgreSqlContainer('postgres:17-alpine').start()
    await runMigrations({ databaseUrl: container.getConnectionUri(), direction: 'up', partmanOptional: true })
    pool = new Pool({ connectionString: container.getConnectionUri(), max: 5 })
    audit = new AuditQueue(pool, { flushIntervalMs: 60_000 })
    kms = new LocalKms([randomBytes(32)])
    app = buildApp(kms)
    for (const level of ['debug', 'info', 'warn', 'error', 'audit'] as const) {
        vi.spyOn(logger, level).mockImplementation((event: string, fields?: Record<string, unknown>) => {
            logLines.push(JSON.stringify({ event, fields }))
        })
    }
}, 120_000)

beforeEach(async () => {
    await audit.flush()
    await pool.query('TRUNCATE integrations, integration_secrets, audit_log, idempotency_keys CASCADE')
})

afterEach(() => {
    const seen = responses.splice(0)
    const logged = logLines.splice(0)
    // Every response and every log line of every test, not only the read routes.
    for (const { path, text } of seen) {
        // Resolve returns the access token. The change feed returns every secret, and no other route does.
        const forbidden = path.startsWith('/changes')
            ? []
            : path === '/resolve'
              ? NEVER_RETURNED
              : [ACCESS_TOKEN, ...NEVER_RETURNED]
        for (const secret of forbidden) {
            expect(text, `${path} returned a secret`).not.toContain(secret)
        }
    }
    for (const line of logged) {
        for (const secret of [ACCESS_TOKEN, ...NEVER_RETURNED]) {
            expect(line).not.toContain(secret)
        }
    }
})

afterAll(async () => {
    vi.restoreAllMocks()
    await pool?.end()
    await container?.stop()
})

describe('CRUD', () => {
    it('creates, reads, lists, patches and deletes a row', async () => {
        const created = await create({}, { userId: 7 })
        expect(created).toMatchObject({
            legacy_id: null,
            reference: created.id,
            team_id: TEAM_A,
            kind: 'hubspot',
            integration_id: 'portal-1',
            auth_type: 'oauth',
            display_name: 'Portal one',
            errors: '',
            is_source_row: false,
            version: 1,
            source_version: null,
        })
        expect(created).not.toHaveProperty('sensitive_config')

        const read = await call('GET', `/${created.id}`)
        expect(read.status).toBe(200)
        expect(read.json).toEqual(created)
        expect(read.headers.get('ETag')).toBe('"1"')

        const listed = await call('GET', '/?kind=hubspot&where.region=%22us%22')
        expect(listed.json.results.map((r: any) => r.id)).toEqual([created.id])

        const patched = await call('PATCH', `/${created.id}`, {
            headers: { 'If-Match': '"1"' },
            body: {
                config_patch: { refreshed_at: 1_800_000_100 },
                config_remove: ['display_name'],
                sensitive_config_patch: { access_token: 'fake-rotated-token' },
                errors: 'TOKEN_REFRESH_FAILED',
            },
        })
        expect(patched.status).toBe(200)
        expect(patched.json).toMatchObject({ version: 2, errors: 'TOKEN_REFRESH_FAILED', display_name: 'portal-1' })
        expect(patched.json.config).toEqual({ region: 'us', refreshed_at: 1_800_000_100, expires_in: 3600 })

        const resolved = await call('POST', '/resolve', { body: { refs: [created.id] } })
        expect(resolved.json.records[created.id].credentials).toEqual({ access_token: 'fake-rotated-token' })
        expect(resolved.headers.get('Cache-Control')).toBe('no-store')

        expect((await call('DELETE', `/${created.id}`, { headers: { 'If-Match': '2' } })).status).toBe(204)
        expect((await call('GET', `/${created.id}`)).status).toBe(404)
        expect((await call('GET', '/')).json.results).toEqual([])
        expect((await call('POST', '/resolve', { body: { refs: [created.id] } })).json.missing).toEqual([created.id])

        const stored = await pool.query('SELECT count(*)::int AS n FROM integration_secrets')
        expect(stored.rows[0].n).toBe(0)
    })

    it('stores secrets only as ciphertext', async () => {
        const created = await create()
        const rows = await pool.query(
            `SELECT i.config::text AS config, s.ciphertext, s.wrapped_dek, s.key_id
             FROM integrations i JOIN integration_secrets s ON s.integration_id = i.id WHERE i.id = $1`,
            [created.id]
        )
        const row = rows.rows[0]
        for (const secret of [ACCESS_TOKEN, ...NEVER_RETURNED]) {
            expect(row.config).not.toContain(secret)
            expect(Buffer.from(row.ciphertext).includes(Buffer.from(secret))).toBe(false)
        }
        expect(row.key_id).toMatch(/^local:/)
    })

    it('does not write or bump the version for a patch that changes nothing', async () => {
        const created = await create()
        const res = await call('PATCH', `/${created.id}`, {
            body: { config_patch: { region: 'us' }, sensitive_config_patch: { access_token: ACCESS_TOKEN } },
        })
        expect(res.json.version).toBe(1)
        expect((await auditRows()).filter((row) => row.operation === 'update')).toEqual([])
    })

    it('makes a patched key readable again on a row with unreadable legacy keys', async () => {
        const created = await create({ sensitive_config: { refresh_token: REFRESH_TOKEN } })
        await pool.query(`UPDATE integration_secrets SET legacy_unreadable_keys = '{access_token}'`)
        const resolve = async (): Promise<any> =>
            (await call('POST', '/resolve', { body: { refs: [created.id] } })).json
        expect((await resolve()).errors[created.id].code).toBe('unreadable_secret')

        await call('PATCH', `/${created.id}`, { body: { sensitive_config_patch: { access_token: 'fake-restored' } } })

        expect((await resolve()).records[created.id].credentials).toEqual({ access_token: 'fake-restored' })
        const stored = await pool.query('SELECT legacy_unreadable_keys FROM integration_secrets')
        expect(stored.rows[0].legacy_unreadable_keys).toEqual([])
    })

    it.each([
        ['an unknown kind format', { kind: 'Not A Kind' }, 400, 'validation'],
        ['an owner in the body', { owner: { type: 'team', id: TEAM_B } }, 400, 'validation'],
        ['a team id in the body', { team_id: TEAM_B }, 400, 'validation'],
        ['an unknown auth type', { auth_type: 'magic' }, 422, 'unsupported_auth_type'],
        ['a config that is not an object', { config: [1, 2] }, 400, 'validation'],
    ])('rejects a create with %s', async (_label, overrides, status, code) => {
        const res = await call('POST', '/', { body: newIntegration(overrides) })
        expect(res.status).toBe(status)
        expect(res.json.error.code).toBe(code)
        expect((await pool.query('SELECT count(*)::int AS n FROM integrations')).rows[0].n).toBe(0)
    })

    it('rejects a body that is not JSON with a 400, after the auth check', async () => {
        expect((await call('POST', '/', { body: '{not json' })).status).toBe(400)
        expect((await call('POST', '/', { body: '{not json', noToken: true })).status).toBe(401)
    })

    it('answers a duplicate external id with a conflict', async () => {
        await create()
        const res = await call('POST', '/', { body: newIntegration() })
        expect(res.status).toBe(409)
        expect(res.json.error.code).toBe('conflict')
    })

    it('reads a migrated row by its legacy id', async () => {
        const inserted = await insertIntegration(pool, {
            owner: { type: 'team', id: TEAM_A },
            kind: 'slack',
            externalId: 'T123',
            authType: 'oauth',
            legacyId: 4242,
        })
        expect(inserted.status).toBe('ok')
        const res = await call('GET', '/4242')
        expect(res.json).toMatchObject({ reference: '4242', legacy_id: 4242, kind: 'slack' })
    })

    it('pages the list with a cursor, oldest first or newest first', async () => {
        const ids: string[] = []
        for (let i = 0; i < 5; i++) {
            ids.push((await create({ integration_id: `portal-${i}`, sensitive_config: {} })).id)
        }
        for (const [newestFirst, expected] of [
            [false, ids],
            [true, [...ids].reverse()],
        ] as const) {
            const seen: string[] = []
            let next: string | null = null
            do {
                const query: string = `?limit=2&newest_first=${newestFirst}${next ? `&after=${next}` : ''}`
                const page = await call('GET', `/${query}`)
                expect(page.status).toBe(200)
                seen.push(...page.json.results.map((r: any) => r.id))
                next = page.json.next
            } while (next)
            expect(seen).toEqual(expected)
        }
    })

    it.each([
        ['an unknown filter', '?team_id=1'],
        ['a reserved config key', '?where.auth_type=%22oauth%22'],
        ['a where value that is not JSON', '?where.region=us'],
        ['a limit past the maximum', '?limit=5000'],
        ['a forged cursor', '?after=bm90LWEtY3Vyc29y'],
    ])('rejects a list with %s', async (_label, query) => {
        const res = await call('GET', `/${query}`)
        expect(res.status).toBe(400)
        expect(res.json.error.code).toBe('validation')
    })

    it('lists source rows only when asked', async () => {
        await create({ integration_id: 'plain', sensitive_config: {} })
        await create({ integration_id: 'source', is_source_row: true, sensitive_config: {} })
        const ids = async (query: string): Promise<string[]> =>
            (await call('GET', `/${query}`)).json.results.map((r: any) => r.integration_id)
        expect(await ids('')).toEqual(['plain'])
        expect(await ids('?source_rows=only')).toEqual(['source'])
        expect(await ids('?source_rows=include')).toEqual(['plain', 'source'])
    })
})

describe('audit write safety', () => {
    it.each([
        ['a NUL', 'caller\u0000x', 'callerx'],
        ['a lone surrogate', 'caller\uD800x', 'caller\uFFFDx'],
    ])('stores a batch whose caller holds %s', async (_label, caller, stored) => {
        const entry = {
            actor: { deployment: WEB, caller, userId: null, jti: 'j', requestId: 'r' },
            occurredAt: new Date(),
            operation: 'read',
            outcome: 'ok',
            ownerType: 'team',
            ownerId: TEAM_A,
            integrationId: null,
            kind: 'hubspot',
        }

        await insertAuditRows(pool, [entry, { ...entry, actor: { ...entry.actor, caller: 'plain' } }])

        const rows = (await pool.query('SELECT caller FROM audit_log')).rows.map((row) => row.caller)
        expect(rows.sort()).toEqual([stored, 'plain'].sort())
    })
})

describe('patch audit', () => {
    it('audits a patch that changes nothing as a read', async () => {
        const created = await create()

        const res = await call('PATCH', `/${created.id}`, { ops: ['write'], body: {} })

        expect(res.status).toBe(200)
        expect((await auditRows()).map((row) => row.operation)).toEqual(['create', 'read'])
    })
})

describe('idempotency key cleanup', () => {
    it('deletes expired keys and keeps live ones', async () => {
        await pool.query(
            `INSERT INTO idempotency_keys (deployment, owner_type, owner_id, operation, key, request_hash, expires_at)
             VALUES ($1, 'team', 1, 'create', 'old', '\\x00', now() - interval '1 hour'),
                    ($1, 'team', 1, 'create', 'new', '\\x00', now() + interval '1 hour')`,
            [WEB]
        )

        expect(await deleteExpiredIdempotencyKeys(pool)).toBe(1)

        const left = await pool.query('SELECT key FROM idempotency_keys')
        expect(left.rows.map((row) => row.key)).toEqual(['new'])
    })
})

describe('source row grants', () => {
    // temporal-worker-batch-exports may read postgresql rows but has no source-row grant.
    async function setup(): Promise<{ plain: any; source: any }> {
        const plain = await create({ kind: 'postgresql', integration_id: 'plain', sensitive_config: {} })
        const source = await create({
            kind: 'postgresql',
            integration_id: 'source',
            is_source_row: true,
            sensitive_config: {},
        })
        return { plain, source }
    }

    it('refuses a deployment with no grant on every route that reads a source row', async () => {
        const { plain, source } = await setup()
        const as = { deployment: BATCH_EXPORTS, ops: undefined }

        expect((await call('GET', `/${plain.id}`, as)).status).toBe(200)
        for (const res of [
            await call('GET', `/${source.id}`, as),
            await call('POST', '/batch-get', { ...as, body: { refs: [plain.id, source.id] } }),
            await call('POST', '/resolve', { ...as, body: { refs: [source.id] } }),
            await call('GET', '/?source_rows=only', as),
            await call('GET', '/?source_rows=include', as),
        ]) {
            expect(res.status).toBe(403)
            expect(res.json.error.code).toBe('forbidden_kind')
        }
    })

    it('lists the ordinary rows of a deployment with no grant', async () => {
        const { plain } = await setup()

        const res = await call('GET', '/', { deployment: BATCH_EXPORTS })

        expect(res.json.results.map((row: any) => row.id)).toEqual([plain.id])
    })

    it('lets a deployment with the grant list and read source rows', async () => {
        const { source } = await setup()

        const res = await call('GET', '/?source_rows=only', { deployment: WORKER })

        expect(res.json.results.map((row: any) => row.id)).toEqual([source.id])
    })
})

describe('upsert', () => {
    it('creates a row, then replaces its config and whole secret blob', async () => {
        const first = await call('PUT', '/upsert', { body: newIntegration() })
        expect(first.status).toBe(201)
        expect(first.json.created).toBe(true)

        const second = await call('PUT', '/upsert', {
            body: newIntegration({ config: { region: 'us' }, sensitive_config: { access_token: 'fake-new-token' } }),
        })
        expect(second.status).toBe(200)
        expect(second.json).toMatchObject({ created: false, record: { id: first.json.record.id, version: 2 } })
        expect(second.json.record.config).toEqual({ region: 'us' })

        const resolved = await call('POST', '/resolve', { body: { refs: [first.json.record.id] } })
        expect(resolved.json.records[first.json.record.id].credentials).toEqual({ access_token: 'fake-new-token' })
    })

    it.each([
        ['changes the region', { region: 'eu' }, 'region'],
        ['drops the region', { display_name: 'x' }, 'region'],
        ['adds an instance url', { region: 'us', instance_url: 'https://example.com' }, 'instance_url'],
    ])('refuses an upsert of an existing row that %s', async (_label, config, key) => {
        await call('PUT', '/upsert', { body: newIntegration() })
        const res = await call('PUT', '/upsert', { body: newIntegration({ config }) })
        expect(res.status).toBe(400)
        expect(res.json.error).toMatchObject({ code: 'validation', details: { keys: [key] } })
    })

    it('answers a row with another auth type with a conflict', async () => {
        await create()
        const res = await call('PUT', '/upsert', { body: newIntegration({ auth_type: 'token' }) })
        expect(res.status).toBe(409)
    })

    it('makes concurrent upserts of a null external id create one row', async () => {
        const body = newIntegration({ integration_id: null, sensitive_config: {} })
        const results = await Promise.all([1, 2, 3, 4].map(() => call('PUT', '/upsert', { body })))
        expect(results.filter((res) => res.json.created)).toHaveLength(1)
        expect((await pool.query('SELECT count(*)::int AS n FROM integrations')).rows[0].n).toBe(1)
    })
})

describe('identity fields', () => {
    it.each([
        ['changes the region', { config_patch: { region: 'eu' } }, 'region'],
        ['removes the region', { config_remove: ['region'] }, 'region'],
        ['sets an installation id', { config_patch: { installation_id: 7 } }, 'installation_id'],
        ['sets an instance url', { config_patch: { instance_url: 'https://example.com' } }, 'instance_url'],
    ])('refuses a patch that %s', async (_label, body, key) => {
        const created = await create()
        const res = await call('PATCH', `/${created.id}`, { body })
        expect(res.status).toBe(400)
        expect(res.json.error).toMatchObject({ code: 'validation', details: { keys: [key] } })
        expect(res.json.error.message).toContain(key)
        expect((await call('GET', `/${created.id}`)).json.config.region).toBe('us')
    })

    it('refuses to change the external id through a patch', async () => {
        const created = await create()
        const res = await call('PATCH', `/${created.id}`, { body: { integration_id: 'portal-2' } })
        expect(res.status).toBe(400)
        expect(res.json.error.code).toBe('validation')
    })

    it('allows a patch that sets an identity key to its current value', async () => {
        const created = await create()
        const res = await call('PATCH', `/${created.id}`, { body: { config_patch: { region: 'us' } } })
        expect(res.status).toBe(200)
    })
})

describe('team isolation', () => {
    it.each([
        ['GET', (ref: string) => `/${ref}`, undefined],
        ['PATCH', (ref: string) => `/${ref}`, { config_patch: { region: 'eu' } }],
        ['DELETE', (ref: string) => `/${ref}`, undefined],
    ])('answers %s of another team row with 404', async (method, path, body) => {
        const created = await create()
        const res = await call(method, path(created.id), { team: TEAM_B, body })
        expect(res.status).toBe(404)
        expect(res.json.error.code).toBe('not_found')

        const unchanged = await call('GET', `/${created.id}`)
        expect(unchanged.json.version).toBe(1)
    })

    it('reports another team row as missing in batch-get and resolve, and never lists it', async () => {
        const created = await create()
        for (const path of ['/batch-get', '/resolve']) {
            const res = await call('POST', path, { team: TEAM_B, body: { refs: [created.id] } })
            expect(res.json).toMatchObject({ records: {}, missing: [created.id] })
        }
        expect((await call('GET', '/', { team: TEAM_B })).json.results).toEqual([])
    })

    it('lets two teams use the same external id', async () => {
        await create()
        await create({}, { team: TEAM_B })
        expect((await pool.query('SELECT count(*)::int AS n FROM integrations')).rows[0].n).toBe(2)
    })
})

describe('authorization', () => {
    it('rejects token replay in one app and across apps that share Postgres', async () => {
        const kms = new LocalKms([randomBytes(32)])
        const first = buildApp(kms, new PostgresReplayStore(pool))
        const second = buildApp(kms, new PostgresReplayStore(pool))
        const sameAppToken = await token({ ops: ['read'] })
        const crossAppToken = await token({ ops: ['read'] })
        const request = (target: Hono, bearer: string): Response | Promise<Response> =>
            target.request('/v1/integrations', { headers: { Authorization: `Bearer ${bearer}` } })

        expect((await request(first, sameAppToken)).status).toBe(200)
        expect((await request(first, sameAppToken)).status).toBe(401)
        expect((await request(first, crossAppToken)).status).toBe(200)
        expect((await request(second, crossAppToken)).status).toBe(401)
    })

    it.each([
        ['POST', '/', newIntegration()],
        ['PUT', '/upsert', newIntegration()],
        ['PATCH', '/REF', { config_patch: { region: 'eu' } }],
        ['DELETE', '/REF', undefined],
        ['GET', '/REF', undefined],
        ['GET', '/', undefined],
        ['POST', '/batch-get', { refs: ['REF'] }],
    ])('refuses %s %s for a cdp token', async (method, path, body) => {
        const created = await create({ integration_id: 'existing' })
        const withRef = (value: string): string => value.replace('REF', created.id)
        const res = await call(method, withRef(path), {
            deployment: CDP,
            ops: [method === 'DELETE' ? 'delete' : method === 'GET' || path === '/batch-get' ? 'read' : 'write'],
            body: body === undefined ? undefined : JSON.parse(withRef(JSON.stringify(body))),
        })
        expect(res.status).toBe(403)
        expect(res.json.error.code).toBe('forbidden_op')
        expect((await call('GET', `/${created.id}`)).json.version).toBe(1)
    })

    it('lets a cdp token resolve', async () => {
        const created = await create()
        const res = await call('POST', '/resolve', { deployment: CDP, ops: ['resolve'], body: { refs: [created.id] } })
        expect(res.status).toBe(200)
        expect(res.json.records[created.id].credentials).toEqual({ access_token: ACCESS_TOKEN })
    })

    it('refuses a write when the token does not hold the write op', async () => {
        const res = await call('POST', '/', { ops: ['read'], body: newIntegration() })
        expect(res.status).toBe(403)
    })

    it('refuses a delete for a worker token', async () => {
        const created = await create()
        const res = await call('DELETE', `/${created.id}`, { deployment: WORKER, ops: ['delete'] })
        expect(res.status).toBe(403)
        expect(res.json.error.code).toBe('forbidden_op')
    })

    it('limits a kind-narrowed token to its kinds', async () => {
        const hubspot = await create()
        await create({ kind: 'slack', integration_id: 'T1', sensitive_config: {} })

        expect((await call('GET', `/${hubspot.id}`, { kinds: ['slack'] })).json.error.code).toBe('forbidden_kind')
        expect((await call('POST', '/', { kinds: ['slack'], body: newIntegration() })).status).toBe(403)
        expect(
            (await call('POST', '/resolve', { kinds: ['slack'], body: { refs: [hubspot.id] } })).json.error.code
        ).toBe('forbidden_kind')
        const listed = await call('GET', '/', { kinds: ['slack'] })
        expect(listed.json.results.map((r: any) => r.kind)).toEqual(['slack'])
    })

    it('limits a ref-narrowed token to its refs, and refuses lists', async () => {
        const one = await create({ integration_id: 'one', sensitive_config: {} })
        const two = await create({ integration_id: 'two', sensitive_config: {} })

        expect((await call('GET', `/${one.id}`, { refs: [one.id] })).status).toBe(200)
        expect((await call('GET', `/${two.id}`, { refs: [one.id] })).status).toBe(403)
        expect((await call('POST', '/batch-get', { refs: [one.id], body: { refs: [one.id, two.id] } })).status).toBe(
            403
        )
        expect((await call('GET', '/', { refs: [one.id] })).status).toBe(403)
    })

    it('answers a request with no token with 401', async () => {
        const res = await call('POST', '/resolve', { noToken: true, body: { refs: ['1'] } })
        expect(res.status).toBe(401)
        expect(res.json.error.code).toBe('unauthorized')
    })
})

describe('optimistic concurrency', () => {
    it.each([
        ['PATCH', { config_patch: { region: 'eu' } }],
        ['DELETE', undefined],
    ])('answers %s with a stale If-Match with version_mismatch', async (method, body) => {
        const created = await create()
        await call('PATCH', `/${created.id}`, { body: { errors: 'something' } })

        const res = await call(method, `/${created.id}`, { headers: { 'If-Match': '"1"' }, body })
        expect(res.status).toBe(412)
        expect(res.json.error).toMatchObject({ code: 'version_mismatch', details: { current_version: 2 } })
        expect((await call('GET', `/${created.id}`)).json.version).toBe(2)
    })

    it('rejects an If-Match that is not a version', async () => {
        const created = await create()
        const res = await call('PATCH', `/${created.id}`, { headers: { 'If-Match': 'W/"abc"' }, body: {} })
        expect(res.status).toBe(400)
    })
})

describe('idempotent create', () => {
    it('returns the first result for a replay with the same key and body', async () => {
        const headers = { 'Idempotency-Key': 'create-once-123' }
        const first = await call('POST', '/', { headers, body: newIntegration() })
        const second = await call('POST', '/', { headers, body: newIntegration() })

        expect(first.status).toBe(201)
        expect(second.status).toBe(201)
        expect(second.json.id).toBe(first.json.id)
        expect(second.headers.get('Idempotent-Replayed')).toBe('true')
        expect((await pool.query('SELECT count(*)::int AS n FROM integrations')).rows[0].n).toBe(1)
    })

    it('answers a reused key with another body with a conflict', async () => {
        const headers = { 'Idempotency-Key': 'create-once-456' }
        await call('POST', '/', { headers, body: newIntegration() })
        const res = await call('POST', '/', { headers, body: newIntegration({ integration_id: 'portal-2' }) })
        expect(res.status).toBe(409)
        expect((await pool.query('SELECT count(*)::int AS n FROM integrations')).rows[0].n).toBe(1)
    })

    it('keeps keys of different deployments apart', async () => {
        const headers = { 'Idempotency-Key': 'create-once-shared' }
        const a = await call('POST', '/', { headers, body: newIntegration() })
        const b = await call('POST', '/', {
            headers,
            deployment: WORKER,
            body: newIntegration({ integration_id: 'portal-2' }),
        })
        expect(b.status).toBe(201)
        expect(b.json.id).not.toBe(a.json.id)
        expect(b.headers.get('Idempotent-Replayed')).toBeNull()
    })

    it('keeps keys of different teams apart', async () => {
        const headers = { 'Idempotency-Key': 'create-once-789' }
        const a = await call('POST', '/', { headers, body: newIntegration() })
        const b = await call('POST', '/', { headers, team: TEAM_B, body: newIntegration() })
        expect(b.json.id).not.toBe(a.json.id)
        expect(b.headers.get('Idempotent-Replayed')).toBeNull()
    })
})

describe('resolve', () => {
    it('returns credentials without refresh tokens or client secrets, and the token expiry', async () => {
        const created = await create()
        const res = await call('POST', '/resolve', { body: { refs: [created.id, '999999'] } })
        expect(res.status).toBe(200)
        expect(res.json).toEqual({
            records: {
                [created.id]: {
                    record: created,
                    credentials: { access_token: ACCESS_TOKEN },
                    expires_at: new Date((1_800_000_000 + 3600) * 1000).toISOString(),
                },
            },
            missing: ['999999'],
            errors: {},
        })
    })

    it('answers a row with unreadable legacy keys with unreadable_secret for that ref only', async () => {
        const good = await create({ integration_id: 'good' })
        const bad = await create({ integration_id: 'bad' })
        await pool.query(
            `UPDATE integration_secrets SET legacy_unreadable_keys = '{refresh_token}' WHERE integration_id = $1`,
            [bad.id]
        )

        const res = await call('POST', '/resolve', { body: { refs: [good.id, bad.id] } })
        expect(Object.keys(res.json.records)).toEqual([good.id])
        expect(res.json.errors[bad.id]).toMatchObject({
            code: 'unreadable_secret',
            details: { keys: ['refresh_token'] },
        })
    })

    it('answers a ciphertext copied from another row with unreadable_secret', async () => {
        const source = await create({ integration_id: 'source' })
        const target = await create({ integration_id: 'target', sensitive_config: { access_token: 'fake-other' } })
        await pool.query(
            `UPDATE integration_secrets t SET key_id = s.key_id, wrapped_dek = s.wrapped_dek, ciphertext = s.ciphertext, nonce = s.nonce
             FROM integration_secrets s WHERE s.integration_id = $1 AND t.integration_id = $2`,
            [source.id, target.id]
        )
        const res = await call('POST', '/resolve', { body: { refs: [target.id] } })
        expect(res.json.errors[target.id].code).toBe('unreadable_secret')
    })

    it('returns empty credentials for a row with no secret', async () => {
        const created = await create({ sensitive_config: {} })
        const res = await call('POST', '/resolve', { body: { refs: [created.id] } })
        expect(res.json.records[created.id]).toMatchObject({ credentials: {} })
    })

    it('answers both refs of a migrated row', async () => {
        const inserted = await insertIntegration(pool, {
            owner: { type: 'team', id: TEAM_A },
            kind: 'slack',
            externalId: 'T9',
            authType: 'oauth',
            legacyId: 77,
        })
        if (inserted.status !== 'ok') {
            throw new Error('insert failed')
        }
        const res = await call('POST', '/resolve', { body: { refs: ['77', inserted.row.id] } })
        expect(Object.keys(res.json.records).sort()).toEqual(['77', inserted.row.id].sort())
    })
})

describe('batch limits', () => {
    const uuid = (i: number): string => `00000000-0000-4000-8000-${String(i).padStart(12, '0')}`

    it.each([
        ['no refs', { refs: [] }, 403, 'forbidden_ref'],
        ['201 refs', { refs: Array.from({ length: 201 }, (_, i) => uuid(i)) }, 403, 'forbidden_ref'],
        ['a ref that is not a legacy id or a UUID', { refs: ['01'] }, 403, 'forbidden_ref'],
        ['an upper-case UUID', { refs: ['0B8A3A8E-4E0A-4F5E-9D7A-1C2B3D4E5F60'] }, 403, 'forbidden_ref'],
        ['an extra field', { refs: ['1'], team_id: TEAM_B }, 400, 'validation'],
    ])('rejects %s', async (_label, body, status, code) => {
        for (const path of ['/batch-get', '/resolve']) {
            const res = await call('POST', path, { body })
            expect(res.status).toBe(status)
            expect(res.json.error.code).toBe(code)
        }
    })

    it('accepts 200 refs', async () => {
        const created = await create({ sensitive_config: {} })
        const refs = [created.id, ...Array.from({ length: 199 }, (_, i) => uuid(i))]
        const res = await call('POST', '/batch-get', { body: { refs } })
        expect(res.status).toBe(200)
        expect(Object.keys(res.json.records)).toEqual([created.id])
        expect(res.json.missing).toHaveLength(199)
    })
})

describe('list across teams', () => {
    async function seed(): Promise<void> {
        await create({ integration_id: 'a1', config: { region: 'us' }, sensitive_config: {} }, { userId: 1 })
        await create({ integration_id: 'a2', config: { region: 'eu' }, sensitive_config: {} }, { userId: 1 })
        await create({ integration_id: 'b1', config: { region: 'us' } }, { team: TEAM_B })
        await create({ kind: 'slack', integration_id: 's1', sensitive_config: {} }, { team: TEAM_B })
    }

    it.each([
        ['every row of the kind', {}, ['a1', 'a2', 'b1']],
        ['a config value', { where: { region: 'us' } }, ['a1', 'b1']],
        ['a config value list', { where_in: { region: ['eu', 'apac'] } }, ['a2']],
        ['a case-insensitive config value', { where_iexact: { region: 'US' } }, ['a1', 'b1']],
        ['team ids', { team_ids: [TEAM_B] }, ['b1']],
        ['excluded team ids', { exclude_team_ids: [TEAM_A] }, ['b1']],
        ['an empty team list', { team_ids: [] }, []],
        ['an external id', { external_id: 'a2' }, ['a2']],
        ['a config key', { has_config_key: 'region' }, ['a1', 'a2', 'b1']],
        ['newest first', { newest_first: true }, ['b1', 'a2', 'a1']],
    ])('selects by %s', async (_label, filter, expected) => {
        await seed()
        const res = await call('POST', '/list-across-teams', {
            team: null,
            ops: ['list_across_teams'],
            body: { kinds: ['hubspot'], ...filter },
        })
        expect(res.status).toBe(200)
        expect(res.json.results.map((r: any) => r.integration_id)).toEqual(expected)
    })

    it('pages with a cursor', async () => {
        await seed()
        const first = await call('POST', '/list-across-teams', {
            team: null,
            ops: ['list_across_teams'],
            body: { kinds: ['hubspot'], limit: 2 },
        })
        const second = await call('POST', '/list-across-teams', {
            team: null,
            ops: ['list_across_teams'],
            body: { kinds: ['hubspot'], limit: 2, after: first.json.next },
        })
        expect([...first.json.results, ...second.json.results].map((r: any) => r.integration_id)).toEqual([
            'a1',
            'a2',
            'b1',
        ])
        expect(second.json.next).toBeNull()
    })

    it.each([
        [WEB, 200],
        [WORKER, 200],
        [CDP, 403],
    ])('answers a %s token with %i', async (deployment, status) => {
        const res = await call('POST', '/list-across-teams', {
            deployment,
            team: null,
            ops: ['list_across_teams'],
            body: { kinds: ['hubspot'] },
        })
        expect(res.status).toBe(status)
    })

    it.each([
        ['no kinds', {}],
        ['a nested path in where', { kinds: ['hubspot'], where: { 'a.b': 1 } }],
        ['a three-level iexact path', { kinds: ['hubspot'], where_iexact: { 'a.b.c': 'x' } }],
        ['a null in where_in', { kinds: ['hubspot'], where_in: { region: [null] } }],
        ['an object in where', { kinds: ['hubspot'], where: { region: { $ne: 1 } } }],
    ])('rejects a filter with %s', async (_label, body) => {
        const res = await call('POST', '/list-across-teams', { team: null, ops: ['list_across_teams'], body })
        expect(res.status).toBe(400)
    })
})

describe('audit', () => {
    it('keeps the access time when a queued entry is flushed', async () => {
        const occurredAt = new Date('2020-01-02T03:04:05.678Z')
        audit.enqueue([
            {
                actor: { deployment: WEB, caller: 'test', userId: null, jti: 'jti', requestId: 'queued-read' },
                occurredAt,
                operation: 'read',
                outcome: 'ok',
                ownerType: 'team',
                ownerId: TEAM_A,
                integrationId: null,
                kind: 'hubspot',
            },
        ])

        await audit.flush()

        const rows = await pool.query('SELECT occurred_at FROM audit_log')
        expect(rows.rows.map((row) => row.occurred_at.toISOString())).toEqual([occurredAt.toISOString()])
        const line = logLines
            .map((value) => JSON.parse(value))
            .find((value) => value.fields?.request_id === 'queued-read')
        expect(line?.fields.occurred_at).toBe(occurredAt.toISOString())
    })

    it('writes one row per changed record in the write transaction, and queues read rows', async () => {
        const created = await create()
        await call('PATCH', `/${created.id}`, { body: { sensitive_config_patch: { access_token: 'fake-rotated' } } })
        await call('GET', `/${created.id}`)
        await call('POST', '/resolve', { body: { refs: [created.id] } })
        await call('DELETE', `/${created.id}`)

        const rows = await auditRows()
        expect(rows.map((row) => row.operation).sort()).toEqual(['create', 'delete', 'read', 'resolve', 'update'])
        expect(rows.every((row) => row.owner_id === String(TEAM_A))).toBe(true)
        expect(rows.find((row) => row.operation === 'resolve')?.fields).toEqual(['access_token'])
        expect(rows.find((row) => row.operation === 'create')?.fields).toEqual([
            'access_token',
            'client_secret',
            'refresh_token',
        ])
        expect(JSON.stringify(rows)).not.toContain('fake-rotated')
    })

    it('writes one row per record a cross-team list returns, with each row team', async () => {
        await create({ sensitive_config: {} })
        await create({ sensitive_config: {} }, { team: TEAM_B })
        await call('POST', '/list-across-teams', {
            team: null,
            ops: ['list_across_teams'],
            body: { kinds: ['hubspot'] },
        })

        const rows = (await auditRows()).filter((row) => row.operation === 'list_across_teams')
        expect(rows.map((row) => row.owner_id).sort()).toEqual([String(TEAM_A), String(TEAM_B)])
    })

    it('writes one stdout line per audit row, with field names and no values', async () => {
        const created = await create()
        await call('PATCH', `/${created.id}`, { body: { sensitive_config_patch: { access_token: 'fake-rotated' } } })
        await call('GET', `/${created.id}`)

        const lines = logLines.map((line) => JSON.parse(line)).filter((line) => line.event === 'integrations:audited')
        expect(lines.map((line) => line.fields.operation).sort()).toEqual(['create', 'read', 'update'])
        expect(lines.find((line) => line.fields.operation === 'create').fields).toMatchObject({
            deployment: WEB,
            owner_id: TEAM_A,
            integration_id: created.id,
            kind: 'hubspot',
            outcome: 'ok',
            fields: ['access_token', 'client_secret', 'refresh_token'],
        })
        expect(JSON.stringify(lines)).not.toContain('fake-rotated')
    })

    it('writes the stdout line for a read row that the full queue drops', async () => {
        const small = new AuditQueue(pool, { maxPending: 0, batchSize: 100, flushIntervalMs: 60_000 })
        small.enqueue([
            {
                actor: { deployment: WEB, caller: 'test', userId: null, jti: 'jti', requestId: 'req' },
                occurredAt: new Date(),
                operation: 'read',
                outcome: 'ok',
                ownerType: 'team',
                ownerId: TEAM_A,
                integrationId: null,
                kind: 'hubspot',
            },
        ])
        expect(small.size).toBe(0)
        expect(logLines.filter((line) => line.includes('integrations:audited'))).toHaveLength(1)
    })

    it('drops and counts read rows when the queue is full', async () => {
        const small = new AuditQueue(pool, { maxPending: 2, batchSize: 100, flushIntervalMs: 60_000 })
        const before = await droppedTotal()
        const entry = {
            actor: { deployment: WEB, caller: 'test', userId: null, jti: 'jti', requestId: 'req' },
            occurredAt: new Date(),
            operation: 'read',
            outcome: 'ok',
            ownerType: 'team',
            ownerId: TEAM_A,
            integrationId: null,
            kind: 'hubspot',
        }
        small.enqueue([entry, entry, entry])
        expect(small.size).toBe(2)
        expect((await droppedTotal()) - before).toBe(1)
        await small.stop()
        expect((await pool.query('SELECT count(*)::int AS n FROM audit_log')).rows[0].n).toBe(2)
    })
})

async function droppedTotal(): Promise<number> {
    const metric = await register.getSingleMetric('credentials_service_audit_dropped_total')?.get()
    return (metric?.values ?? [])
        .filter((value) => value.labels['reason'] === 'queue_full')
        .reduce((sum, value) => sum + value.value, 0)
}

describe('where filters', () => {
    it('binds an injection-shaped value as data', async () => {
        await create()
        const value = encodeURIComponent(JSON.stringify(`us' OR '1'='1`))
        const res = await call('GET', `/?kind=hubspot&where.region=${value}`)
        expect(res.status).toBe(200)
        expect(res.json.results).toEqual([])
        expect((await pool.query('SELECT count(*)::int AS n FROM integrations')).rows[0].n).toBe(1)
    })

    it.each(["region'; DROP TABLE integrations;--", 'region" OR 1=1', "a'b"])(
        'refuses the injection-shaped key %j',
        async (key) => {
            const res = await call('GET', `/?where.${encodeURIComponent(key)}=1`)
            expect(res.status).toBe(400)
            const body = await call('POST', '/list-across-teams', {
                team: null,
                ops: ['list_across_teams'],
                body: { kinds: ['hubspot'], where: { [key]: 1 } },
            })
            expect(body.status).toBe(400)
        }
    )

    // The routes validate keys, so this reaches the query layer directly to prove the SQL binds them too.
    it('binds an injection-shaped key in the query layer', async () => {
        await create()
        const page = await listIntegrations(
            pool,
            { type: 'team', id: TEAM_A },
            {
                kinds: null,
                authTypes: null,
                externalId: null,
                sourceRows: 'include',
                where: { "region' OR '1'='1": 'us' },
                whereIn: { "x'); DROP TABLE integrations;--": ['a'] },
                whereIexact: { "a'b.c'd": 'x' },
                hasConfigKey: "x' OR '1'='1",
            },
            { limit: 10, newestFirst: false, after: null }
        )
        expect(page.rows).toEqual([])
        expect((await pool.query('SELECT count(*)::int AS n FROM integrations')).rows[0].n).toBe(1)
    })
})

describe('KMS outage', () => {
    class DownKms implements Kms {
        readonly provider = 'local'
        async generateDataKey(_context: EncryptionContext): Promise<never> {
            throw new KmsError('unavailable', 'KMS did not answer')
        }
        async decrypt(): Promise<never> {
            throw new KmsError('unavailable', 'KMS did not answer')
        }
        async rewrap(): Promise<never> {
            throw new KmsError('unavailable', 'KMS did not answer')
        }
    }

    it('answers a write with a secret, and a resolve that misses the key cache, with kms_unavailable', async () => {
        const created = await create()
        const down = buildApp(new DownKms())

        const write = await call('POST', '/', { target: down, body: newIntegration({ integration_id: 'other' }) })
        expect(write.status).toBe(503)
        expect(write.json.error.code).toBe('kms_unavailable')

        const resolve = await call('POST', '/resolve', { target: down, body: { refs: [created.id] } })
        expect(resolve.status).toBe(503)
        expect(resolve.json.error.code).toBe('kms_unavailable')

        // A write without secrets needs no KMS.
        const plain = await call('POST', '/', {
            target: down,
            body: newIntegration({ integration_id: 'plain', sensitive_config: {} }),
        })
        expect(plain.status).toBe(201)
    })
})

const BY_EXTERNAL_ID_OPS: IntegrationOp[] = ['read_by_external_id', 'write_by_external_id', 'delete_by_external_id']

function sharedPath(kind: string, externalId: string, query = ''): string {
    return `/by-external-id/${kind}/${encodeURIComponent(externalId)}${query}`
}

async function byExternalId(method: string, path: string, opts: CallOptions = {}): Promise<CallResult> {
    return call(method, path, { team: null, ops: BY_EXTERNAL_ID_OPS, ...opts })
}

async function rowCount(where: string, values: unknown[] = []): Promise<number> {
    const result = await pool.query(`SELECT count(*)::int AS n FROM integrations WHERE ${where}`, values)
    return result.rows[0].n
}

describe('by external id', () => {
    // Two teams share the installation, a third has it only as a source row. Other kinds and ids stay out.
    async function seed(): Promise<Record<string, any>> {
        return {
            a: await create({ integration_id: 'shared' }, { team: TEAM_A }),
            b: await create({ integration_id: 'shared' }, { team: TEAM_B }),
            c: await create({ integration_id: 'shared', is_source_row: true }, { team: TEAM_C }),
            otherId: await create({ integration_id: 'other' }, { team: TEAM_A }),
            otherKind: await create({ kind: 'slack', integration_id: 'shared' }, { team: TEAM_A }),
        }
    }

    it.each([
        ['the live rows of every team, without source rows', '', ['a', 'b']],
        ['source rows too, when asked', '?source_rows=include', ['a', 'b', 'c']],
        ['only the teams named', '?team_id=202', ['b']],
    ])('lists %s', async (_label, query, expected) => {
        const rows = await seed()
        const res = await byExternalId('GET', sharedPath('hubspot', 'shared', query))
        expect(res.status).toBe(200)
        expect(res.json.results.map((r: any) => r.id)).toEqual(expected.map((name) => rows[name].id))
        expect(res.json.results[0]).not.toHaveProperty('sensitive_config')
    })

    it.each([['?source_rows=only'], ['?source_rows=include']])(
        'refuses source rows to a deployment with no grant (%s)',
        async (query) => {
            await create({ kind: 'slack', integration_id: 'shared', is_source_row: true }, { team: TEAM_A })

            const res = await byExternalId('GET', sharedPath('slack', 'shared', query), { deployment: TASKS_AGENT })

            expect(res.status).toBe(403)
            expect(res.json.error.code).toBe('forbidden_kind')
        }
    )

    it('lists only the ordinary rows for a deployment with no source row grant', async () => {
        const plain = await create({ kind: 'slack', integration_id: 'shared' }, { team: TEAM_A })
        await create({ kind: 'slack', integration_id: 'shared', is_source_row: true }, { team: TEAM_B })

        const res = await byExternalId('GET', sharedPath('slack', 'shared'), { deployment: TASKS_AGENT })

        expect(res.json.results.map((r: any) => r.id)).toEqual([plain.id])
    })

    it('pages with a cursor', async () => {
        const rows = await seed()
        const first = await byExternalId('GET', sharedPath('hubspot', 'shared', '?limit=1'))
        const second = await byExternalId('GET', sharedPath('hubspot', 'shared', `?limit=1&after=${first.json.next}`))
        expect([...first.json.results, ...second.json.results].map((r: any) => r.id)).toEqual([rows.a.id, rows.b.id])
        expect(second.json.next).toBeNull()
    })

    it('refuses a token that also names an owner', async () => {
        await seed()
        const res = await call('GET', sharedPath('hubspot', 'shared'), { team: TEAM_A, ops: BY_EXTERNAL_ID_OPS })
        expect(res.status).toBe(401)
    })

    it.each([
        ['the web deployment', WEB, 200],
        ['a worker deployment', WORKER, 403],
        ['a cdp deployment', CDP, 403],
    ])('allows or refuses a read from %s', async (_label, deployment, status) => {
        const res = await byExternalId('GET', sharedPath('hubspot', 'shared'), { deployment })
        expect(res.status).toBe(status)
    })

    it.each([
        ['GET', 'read_by_external_id', undefined],
        ['PATCH', 'write_by_external_id', { config_patch: { region: 'eu' } }],
        ['DELETE', 'delete_by_external_id', undefined],
    ])('refuses a %s whose token lacks %s, or whose deployment is not web', async (method, op, body) => {
        await seed()
        const others = BY_EXTERNAL_ID_OPS.filter((candidate) => candidate !== op)
        const path = sharedPath('hubspot', 'shared')
        expect((await byExternalId(method, path, { ops: others, body })).status).toBe(403)
        for (const deployment of [WORKER, CDP]) {
            expect((await byExternalId(method, path, { deployment, body })).status).toBe(403)
        }
        expect(await rowCount('deleted_at IS NULL')).toBe(5)
    })

    it('refuses a kind that the token does not name', async () => {
        await seed()
        const res = await byExternalId('DELETE', sharedPath('hubspot', 'shared'), { kinds: ['slack'] })
        expect(res.status).toBe(403)
        expect(res.json.error.code).toBe('forbidden_kind')
        expect(await rowCount('deleted_at IS NULL')).toBe(5)
    })

    it('refuses a token that names refs, because no ref is known', async () => {
        const rows = await seed()
        const res = await byExternalId('GET', sharedPath('hubspot', 'shared'), { refs: [rows.a.id] })
        expect(res.status).toBe(403)
    })

    it('patches the rows of every team, secrets included, and writes nothing for an identical patch', async () => {
        const rows = await seed()
        // Move the clock between the rows of one patch, so a row that reads the clock itself gets a later time.
        vi.useFakeTimers({ toFake: ['Date'] })
        onTestFinished(() => {
            vi.useRealTimers()
        })
        const applyPatch = (IntegrationsService.prototype as any).applyPatch
        const spy = vi.spyOn(IntegrationsService.prototype as any, 'applyPatch').mockImplementation(function (
            this: unknown,
            ...args: unknown[]
        ) {
            vi.setSystemTime(Date.now() + 1_000)
            return applyPatch.apply(this, args)
        })
        onTestFinished(() => spy.mockRestore())
        const patch = {
            config_patch: { refreshed_at: 1_800_000_500 },
            sensitive_config_patch: { access_token: 'fake-rotated-token' },
            errors: 'TOKEN_REFRESH_FAILED',
        }
        const res = await byExternalId('PATCH', sharedPath('hubspot', 'shared'), { body: patch, userId: 9 })
        expect(res.status).toBe(200)
        expect(res.json).toEqual({ matched: 2, updated: 2 })

        for (const name of ['a', 'b']) {
            const row = await call('GET', `/${rows[name].id}`, { team: name === 'a' ? TEAM_A : TEAM_B })
            expect(row.json).toMatchObject({
                version: 2,
                errors: 'TOKEN_REFRESH_FAILED',
                config: { refreshed_at: 1_800_000_500 },
            })
            const resolved = await call('POST', '/resolve', {
                team: name === 'a' ? TEAM_A : TEAM_B,
                body: { refs: [rows[name].id] },
            })
            expect(resolved.json.records[rows[name].id].credentials).toEqual({ access_token: 'fake-rotated-token' })
        }
        // Other ids, kinds and source rows are untouched.
        for (const name of ['c', 'otherId', 'otherKind']) {
            expect(await rowCount('id = $1 AND version = 1', [rows[name].id])).toBe(1)
        }

        const again = await byExternalId('PATCH', sharedPath('hubspot', 'shared'), { body: patch })
        expect(again.json).toEqual({ matched: 2, updated: 0 })
        expect(await rowCount('version = 2')).toBe(2)

        const audited = (
            await pool.query(
                `SELECT outcome, owner_id, fields, user_id, occurred_at FROM audit_log
             WHERE operation = 'write_by_external_id' ORDER BY outcome, owner_id`
            )
        ).rows
        expect(audited.map((row) => [row.outcome, row.owner_id])).toEqual([
            ['ok', String(TEAM_A)],
            ['ok', String(TEAM_B)],
            ['unchanged', String(TEAM_A)],
            ['unchanged', String(TEAM_B)],
        ])
        expect(audited[0].occurred_at).toEqual(audited[1].occurred_at)
        expect(audited[2].occurred_at).toEqual(audited[3].occurred_at)
        expect(audited[0].fields).toEqual(['access_token'])
        expect(audited[0].user_id).toBe('9')
    })

    it.each([
        ['an unknown field', { owner: 5 }],
        ['a team id', { team_id: 5 }],
    ])('rejects a patch with %s', async (_label, body) => {
        await seed()
        const res = await byExternalId('PATCH', sharedPath('hubspot', 'shared'), { body })
        expect(res.status).toBe(400)
    })

    it('rejects a bad kind, a bad source_rows and an unknown parameter', async () => {
        for (const path of [
            sharedPath('Not A Kind', 'shared'),
            sharedPath('hubspot', 'shared', '?source_rows=all'),
            sharedPath('hubspot', 'shared', '?owner=1'),
        ]) {
            expect((await byExternalId('GET', path)).status).toBe(400)
        }
    })

    it('deletes the rows of every team and their secrets, once, and audits each row', async () => {
        const rows = await seed()
        const res = await byExternalId('DELETE', sharedPath('hubspot', 'shared'))
        expect(res.status).toBe(200)
        expect(res.json).toEqual({ deleted: 2 })

        expect(await rowCount('deleted_at IS NOT NULL')).toBe(2)
        expect(await rowCount('deleted_at IS NOT NULL AND id = ANY($1::uuid[])', [[rows.a.id, rows.b.id]])).toBe(2)
        const secrets = await pool.query('SELECT integration_id FROM integration_secrets')
        expect(secrets.rows.map((row) => row.integration_id).sort()).toEqual(
            [rows.c.id, rows.otherId.id, rows.otherKind.id].sort()
        )

        // A second call finds no live row.
        expect((await byExternalId('DELETE', sharedPath('hubspot', 'shared'))).json).toEqual({ deleted: 0 })

        const audited = (
            await pool.query(
                `SELECT owner_id, kind, integration_id FROM audit_log
             WHERE operation = 'delete_by_external_id' ORDER BY owner_id`
            )
        ).rows
        expect(audited.map((row) => [row.owner_id, row.kind, row.integration_id])).toEqual([
            [String(TEAM_A), 'hubspot', rows.a.id],
            [String(TEAM_B), 'hubspot', rows.b.id],
        ])

        // The unique key is free again.
        await create({ integration_id: 'shared' }, { team: TEAM_A })
    })

    it('deletes source rows only when asked', async () => {
        const rows = await seed()
        const res = await byExternalId('DELETE', sharedPath('hubspot', 'shared', '?source_rows=only'))
        expect(res.json).toEqual({ deleted: 1 })
        expect(await rowCount('id = $1 AND deleted_at IS NOT NULL', [rows.c.id])).toBe(1)
    })

    it('audits every row a list returns, with its own owner', async () => {
        await seed()
        await byExternalId('GET', sharedPath('hubspot', 'shared'))
        const rows = (await auditRows()).filter((row) => row.operation === 'read_by_external_id')
        expect(rows.map((row) => row.owner_id).sort()).toEqual([String(TEAM_A), String(TEAM_B)])
    })
})

describe('delete owner', () => {
    const ownerOps: IntegrationOp[] = ['delete_owner']

    it('deletes every row and secret of the owner and no other, then does nothing the second time', async () => {
        const a1 = await create({ integration_id: 'a1' }, { team: TEAM_A })
        const a2 = await create({ kind: 'slack', integration_id: 'a2', is_source_row: true }, { team: TEAM_A })
        const b1 = await create({ integration_id: 'a1' }, { team: TEAM_B })
        await call('POST', '/', {
            body: newIntegration({ integration_id: 'keyed' }),
            headers: { 'Idempotency-Key': 'owner-delete-key' },
        })

        const res = await call('DELETE', `/?owner=${TEAM_A}`, { ops: ownerOps })
        expect(res.status).toBe(200)
        expect(res.json).toEqual({ deleted: 3 })

        expect(await rowCount('owner_id = $1 AND deleted_at IS NULL', [TEAM_A])).toBe(0)
        expect(await rowCount('owner_id = $1 AND deleted_at IS NULL', [TEAM_B])).toBe(1)
        const secrets = await pool.query('SELECT integration_id FROM integration_secrets')
        expect(secrets.rows.map((row) => row.integration_id)).toEqual([b1.id])
        expect((await pool.query('SELECT 1 FROM idempotency_keys')).rowCount).toBe(0)
        expect((await call('GET', `/${a1.id}`)).status).toBe(404)
        expect((await call('GET', `/${a2.id}`)).status).toBe(404)

        expect((await call('DELETE', `/?owner=${TEAM_A}`, { ops: ownerOps })).json).toEqual({ deleted: 0 })

        const audited = (await auditRows()).filter((row) => row.operation === 'delete_owner')
        expect(audited).toHaveLength(3)
        expect(audited.every((row) => row.owner_id === String(TEAM_A))).toBe(true)
    })

    it('deletes more rows than one batch holds', async () => {
        await pool.query(
            `INSERT INTO integrations (owner_type, owner_id, kind, external_id, auth_type)
             SELECT 'team', $1, 'hubspot', 'bulk-' || n, 'oauth' FROM generate_series(1, 1100) AS n`,
            [TEAM_A]
        )
        const res = await call('DELETE', `/?owner=${TEAM_A}`, { ops: ownerOps })
        expect(res.json).toEqual({ deleted: 1100 })
        expect(await rowCount('deleted_at IS NULL')).toBe(0)
        expect((await auditRows()).filter((row) => row.operation === 'delete_owner')).toHaveLength(1100)
    })

    it.each([
        ['another owner than the token', `/?owner=${TEAM_B}`, {}, 403],
        ['no owner', '/', {}, 400],
        ['a bad owner', '/?owner=abc', {}, 400],
        ['an unknown parameter', `/?owner=${TEAM_A}&kind=hubspot`, {}, 400],
        ['a token that names kinds', `/?owner=${TEAM_A}`, { kinds: ['hubspot'] }, 403],
        ['a worker deployment', `/?owner=${TEAM_A}`, { deployment: WORKER }, 403],
        ['a cdp deployment', `/?owner=${TEAM_A}`, { deployment: CDP }, 403],
        ['a token without the op', `/?owner=${TEAM_A}`, { ops: ['write'] as IntegrationOp[] }, 403],
        ['a token without an owner', `/?owner=${TEAM_A}`, { team: null }, 401],
    ])('refuses %s and deletes nothing', async (_label, path, opts: CallOptions, status) => {
        await create({}, { team: TEAM_A })
        await create({}, { team: TEAM_B })
        const res = await call('DELETE', path, { ops: ownerOps, ...opts })
        expect(res.status).toBe(status)
        expect(await rowCount('deleted_at IS NULL')).toBe(2)
    })
})

describe('reverse_sync', () => {
    const changeOps: IntegrationOp[] = ['reverse_sync']

    async function changes(query = '', opts: CallOptions = {}): Promise<CallResult> {
        return call('GET', `/changes${query}`, { deployment: REVERSE_SYNC, team: null, ops: changeOps, ...opts })
    }

    it.each([
        ['the reverse-sync deployment', REVERSE_SYNC, 200],
        ['the web deployment', WEB, 403],
        ['a worker deployment', WORKER, 403],
        ['a cdp deployment', CDP, 403],
    ])('is allowed or refused for %s', async (_label, deployment, status) => {
        expect((await changes('', { deployment })).status).toBe(status)
    })

    it('refuses a token without the op, and a token that names refs', async () => {
        const created = await create()
        expect((await changes('', { ops: ['read'], team: TEAM_A })).status).toBe(403)
        expect((await changes('', { refs: [created.id] })).status).toBe(403)
    })

    it('returns the rows of every team in change order, with the whole secret blob, and audits each row', async () => {
        const a = await create({ integration_id: 'a' }, { team: TEAM_A })
        const b = await create({ integration_id: 'b' }, { team: TEAM_B })
        const bare = await create({ integration_id: 'bare', sensitive_config: {} }, { team: TEAM_A })

        const res = await changes()
        expect(res.status).toBe(200)
        expect(res.headers.get('Cache-Control')).toBe('no-store')
        expect(res.json.results.map((item: any) => item.record.id)).toEqual([a.id, b.id, bare.id])
        expect(res.json.results[0]).toMatchObject({
            deleted: false,
            secret: { access_token: ACCESS_TOKEN, refresh_token: REFRESH_TOKEN, client_secret: CLIENT_SECRET },
            secret_error: null,
        })
        expect(res.json.results[2].secret).toEqual({})
        expect(res.json.next).toEqual(expect.any(String))

        const audited = (await auditRows()).filter((row) => row.operation === 'reverse_sync')
        expect(audited.map((row) => [row.owner_id, row.fields])).toEqual([
            [String(TEAM_A), ['access_token', 'client_secret', 'refresh_token']],
            [String(TEAM_B), ['access_token', 'client_secret', 'refresh_token']],
            [String(TEAM_A), []],
        ])
    })

    it('returns the current secret on every live row, and tombstones for deletes', async () => {
        const a = await create({ integration_id: 'a' }, { team: TEAM_A })
        const b = await create({ integration_id: 'b' }, { team: TEAM_A })
        const c = await create({ integration_id: 'c' }, { team: TEAM_A })
        const first = await changes()
        expect(first.json.results).toHaveLength(3)

        await call('PATCH', `/${a.id}`, { body: { config_patch: { refreshed_at: 1_800_000_500 } } })
        await call('PATCH', `/${b.id}`, { body: { sensitive_config_patch: { access_token: 'fake-rotated-token' } } })
        await call('PATCH', `/${c.id}`, {
            body: { sensitive_config_remove: ['access_token', 'refresh_token', 'client_secret'] },
        })
        const deleted = await create({ integration_id: 'd' })
        await call('DELETE', `/${deleted.id}`)

        const second = await changes(`?since=${first.json.next}`)
        const byId = Object.fromEntries(second.json.results.map((item: any) => [item.record.id, item]))
        expect(Object.keys(byId).sort()).toEqual([a.id, b.id, c.id, deleted.id].sort())
        expect(byId[a.id]).toMatchObject({
            secret: { access_token: ACCESS_TOKEN, refresh_token: REFRESH_TOKEN, client_secret: CLIENT_SECRET },
            deleted: false,
        })
        expect(byId[a.id].record.config.refreshed_at).toBe(1_800_000_500)
        expect(byId[b.id].secret).toEqual({
            access_token: 'fake-rotated-token',
            refresh_token: REFRESH_TOKEN,
            client_secret: CLIENT_SECRET,
        })
        // A removed secret reads as an empty blob, so the reader can clear its copy.
        expect(byId[c.id].secret).toEqual({})
        expect(byId[deleted.id]).toMatchObject({ deleted: true, secret: {} })

        // With nothing new, the cursor stays.
        const third = await changes(`?since=${second.json.next}`)
        expect(third.json).toEqual({ results: [], next: second.json.next })
    })

    it('reports a deleted team as tombstones', async () => {
        await create({ integration_id: 'a' }, { team: TEAM_A })
        const first = await changes()
        await call('DELETE', `/?owner=${TEAM_A}`, { ops: ['delete_owner'] })
        const second = await changes(`?since=${first.json.next}`)
        expect(second.json.results.map((item: any) => item.deleted)).toEqual([true])
    })

    it('pages without gaps or repeats, also when many rows share one timestamp', async () => {
        await pool.query(
            `INSERT INTO integrations (owner_type, owner_id, kind, external_id, auth_type)
             SELECT 'team', $1, 'hubspot', 'same-' || n, 'oauth' FROM generate_series(1, 7) AS n`,
            [TEAM_A]
        )
        const seen: string[] = []
        let since = ''
        for (let page = 0; page < 10; page++) {
            const res = await changes(`?limit=3${since}`)
            const ids = res.json.results.map((item: any) => item.record.id)
            seen.push(...ids)
            since = `&since=${res.json.next}`
            if (ids.length < 3) {
                break
            }
        }
        const stored = await pool.query('SELECT id FROM integrations')
        expect(seen).toHaveLength(7)
        expect(new Set(seen)).toEqual(new Set(stored.rows.map((row) => row.id)))
    })

    it('does not pass a row that a slower transaction has not committed yet', async () => {
        const slow = await create({ integration_id: 'slow' })
        const fast = await create({ integration_id: 'fast' })
        const settling = buildApp(kms, undefined, 2)
        await new Promise((resolve) => setTimeout(resolve, 2100))
        const baseline = await changes('', { target: settling })
        expect(baseline.json.results).toHaveLength(2)

        // The transaction starts first, so its updated_at is the older one. It commits last.
        const client = await pool.connect()
        try {
            await client.query('BEGIN')
            await client.query('UPDATE integrations SET updated_at = now(), version = version + 1 WHERE id = $1', [
                slow.id,
            ])
            await call('PATCH', `/${fast.id}`, { body: { config_patch: { refreshed_at: 1_800_000_500 } } })

            // The fast row is newer than the open transaction. The feed must not return it yet.
            const during = await changes(`?since=${baseline.json.next}`, { target: settling })
            expect(during.json).toEqual({ results: [], next: baseline.json.next })
            await client.query('COMMIT')
        } finally {
            client.release()
        }

        await new Promise((resolve) => setTimeout(resolve, 2100))
        const after = await changes(`?since=${baseline.json.next}`, { target: settling })
        expect(after.json.results.map((item: any) => item.record.id)).toEqual([slow.id, fast.id])
    })

    it('limits a request to the kinds it names, and to the kinds of the token', async () => {
        const hubspot = await create({ integration_id: 'h' })
        const slack = await create({ kind: 'slack', integration_id: 's' })
        const ids = (res: CallResult): string[] => res.json.results.map((item: any) => item.record.id)

        expect(ids(await changes('?kind=slack'))).toEqual([slack.id])
        expect(ids(await changes('', { kinds: ['hubspot'] }))).toEqual([hubspot.id])
        expect((await changes('?kind=slack', { kinds: ['hubspot'] })).status).toBe(403)
    })

    it.each([
        ['a bad limit', '?limit=0'],
        ['a limit over the maximum', '?limit=501'],
        ['a bad cursor', '?since=not-a-cursor'],
        ['an unknown parameter', '?team_id=1'],
    ])('rejects %s', async (_label, query) => {
        expect((await changes(query)).status).toBe(400)
    })

    it('reports a secret that cannot be opened for its row and keeps the feed going', async () => {
        const broken = await create({ integration_id: 'broken' })
        const fine = await create({ integration_id: 'fine' })
        await pool.query(`UPDATE integration_secrets SET ciphertext = '\\x00'::bytea WHERE integration_id = $1`, [
            broken.id,
        ])
        const res = await changes()
        expect(res.status).toBe(200)
        expect(res.json.results[0]).toMatchObject({ secret: null, secret_error: 'unreadable_secret' })
        expect(res.json.results[1]).toMatchObject({ secret_error: null })
        expect(res.json.results[1].record.id).toBe(fine.id)
        const audited = (await auditRows()).filter((row) => row.operation === 'reverse_sync')
        expect(audited.map((row) => row.outcome)).toEqual(['unreadable_secret', 'ok'])
    })

    it('answers kms_unavailable when the key service is down, so the poller retries', async () => {
        await create()
        class DownKms implements Kms {
            readonly provider = 'local'
            async generateDataKey(): Promise<never> {
                throw new KmsError('unavailable', 'KMS did not answer')
            }
            async decrypt(): Promise<never> {
                throw new KmsError('unavailable', 'KMS did not answer')
            }
            async rewrap(): Promise<never> {
                throw new KmsError('unavailable', 'KMS did not answer')
            }
        }
        const res = await changes('', { target: buildApp(new DownKms()) })
        expect(res.status).toBe(503)
    })
})

describe('mirror', () => {
    const OLDER_ACCESS_TOKEN = 'fake-older-access-token-j0k1'

    function mirrorRow(legacyId: number, sourceVersion: number, overrides: Record<string, unknown> = {}) {
        return {
            legacy_id: legacyId,
            deleted: false,
            source_version: sourceVersion,
            kind: 'hubspot',
            integration_id: `portal-${legacyId}`,
            auth_type: 'oauth',
            is_source_row: false,
            config: { region: 'us' },
            sensitive_config: { access_token: ACCESS_TOKEN, refresh_token: REFRESH_TOKEN },
            legacy_unreadable_keys: [],
            errors: '',
            created_by_id: 5,
            created_at: '2024-01-01T00:00:00.123456+00:00',
            ...overrides,
        }
    }

    function deleteRow(legacyId: number, tombstone: boolean) {
        return { legacy_id: legacyId, deleted: true, kind: 'hubspot', tombstone }
    }

    async function mirror(
        rows: unknown[],
        opts: CallOptions & { force?: boolean; origin?: string } = {}
    ): Promise<CallResult> {
        const { force = false, origin = 'write', ...callOpts } = opts
        return call('PUT', '/mirror', {
            deployment: CELERY,
            ops: ['mirror'],
            ...callOpts,
            body: { origin, force, rows },
        })
    }

    async function outcomes(rows: unknown[], opts: Parameters<typeof mirror>[1] = {}): Promise<string[]> {
        const res = await mirror(rows, opts)
        expect(res.status).toBe(200)
        return res.json.results.map((result: { outcome: string }) => result.outcome)
    }

    async function stored(legacyId: number) {
        const result = await pool.query(
            `SELECT i.owner_id, i.source_version, i.deleted_at, i.version, i.kind, s.integration_id AS secret_id
             FROM integrations i LEFT JOIN integration_secrets s ON s.integration_id = i.id
             WHERE i.legacy_id = $1`,
            [legacyId]
        )
        return result.rows[0]
    }

    async function resolveAccessToken(legacyId: number): Promise<unknown> {
        const res = await call('POST', '/resolve', { body: { refs: [String(legacyId)] } })
        expect(res.status).toBe(200)
        return res.json.records[String(legacyId)]?.credentials.access_token ?? res.json.errors[String(legacyId)]
    }

    it('creates, updates, answers a resend with unchanged without KMS or audit, and replaces on force', async () => {
        expect(await outcomes([mirrorRow(501, 1, { sensitive_config: { access_token: OLDER_ACCESS_TOKEN } })])).toEqual(
            ['created']
        )
        expect(await outcomes([mirrorRow(501, 2)], { origin: 'retry' })).toEqual(['updated'])
        const generateDataKey = vi.spyOn(kms, 'generateDataKey')
        try {
            expect(await outcomes([mirrorRow(501, 2)])).toEqual(['unchanged'])
            expect(generateDataKey).not.toHaveBeenCalled()
            expect(await outcomes([mirrorRow(501, 2)], { force: true, origin: 'repair' })).toEqual(['updated'])
            expect(generateDataKey).toHaveBeenCalledTimes(1)
        } finally {
            generateDataKey.mockRestore()
        }

        expect(await stored(501)).toMatchObject({ owner_id: String(TEAM_A), source_version: '2', version: 3 })
        expect(await resolveAccessToken(501)).toBe(ACCESS_TOKEN)
        // Two requests can share an occurred_at millisecond, so compare the rows sorted by origin.
        const rows = (await auditRows())
            .filter((row) => row.operation === 'mirror')
            .map((row: any) => [row.outcome, row.fields, row.details])
            .sort((a, b) => a[2].origin.localeCompare(b[2].origin))
        expect(rows).toEqual([
            ['updated', ['access_token', 'refresh_token'], { origin: 'repair', legacy_id: 501, source_version: 2 }],
            ['updated', ['access_token', 'refresh_token'], { origin: 'retry', legacy_id: 501, source_version: 2 }],
            ['created', ['access_token'], { origin: 'write', legacy_id: 501, source_version: 1 }],
        ])
    })

    describe('source_version on reads', () => {
        const MIRRORED_VERSION = 7

        // A mirrored row and a row from POST /, with the same kind in two teams for the cross-team routes.
        async function seedRows(): Promise<{ mirroredId: string; createdId: string }> {
            const res = await mirror([mirrorRow(601, MIRRORED_VERSION)])
            expect(res.json.results[0]).toMatchObject({ legacy_id: 601, outcome: 'created' })
            const created = await create({ integration_id: 'portal-created' })
            return { mirroredId: res.json.results[0].id, createdId: created.id }
        }

        it('returns the mirrored version, and null for a row from POST /, on GET /:ref', async () => {
            const { mirroredId, createdId } = await seedRows()
            for (const [ref, expected] of [
                ['601', MIRRORED_VERSION],
                [mirroredId, MIRRORED_VERSION],
                [createdId, null],
            ] as const) {
                const res = await call('GET', `/${ref}`)
                expect(res.status).toBe(200)
                expect(res.json.source_version).toBe(expected)
            }
        })

        it('returns it from batch-get and resolve', async () => {
            const { createdId } = await seedRows()
            for (const path of ['/batch-get', '/resolve']) {
                const res = await call('POST', path, { body: { refs: ['601', createdId] } })
                expect(res.status).toBe(200)
                const record = (ref: string) => res.json.records[ref].record ?? res.json.records[ref]
                expect(record('601').source_version).toBe(MIRRORED_VERSION)
                expect(record(createdId).source_version).toBeNull()
            }
        })

        it('returns it from the list and the by-external-id route', async () => {
            await seedRows()
            const listed = await call('GET', '/?kind=hubspot')
            expect(listed.status).toBe(200)
            expect(
                Object.fromEntries(listed.json.results.map((r: any) => [r.integration_id, r.source_version]))
            ).toEqual({ 'portal-601': MIRRORED_VERSION, 'portal-created': null })

            const shared = await byExternalId('GET', sharedPath('hubspot', 'portal-601'))
            expect(shared.status).toBe(200)
            expect(shared.json.results.map((r: any) => r.source_version)).toEqual([MIRRORED_VERSION])
        })

        it('returns it from list-across-teams', async () => {
            await seedRows()
            const res = await call('POST', '/list-across-teams', {
                team: null,
                ops: ['list_across_teams'],
                body: { kinds: ['hubspot'] },
            })
            expect(res.status).toBe(200)
            expect(Object.fromEntries(res.json.results.map((r: any) => [r.integration_id, r.source_version]))).toEqual({
                'portal-601': MIRRORED_VERSION,
                'portal-created': null,
            })
        })

        it('keeps the version after a later PATCH of the mirrored row', async () => {
            await seedRows()
            const patched = await call('PATCH', '/601', {
                headers: { 'If-Match': '"1"' },
                body: { config_patch: { display_name: 'Renamed' } },
            })
            expect(patched.status).toBe(200)
            expect(patched.json).toMatchObject({ version: 2, source_version: MIRRORED_VERSION })
        })
    })

    it('refuses a lower version after a higher one and keeps the newer secret', async () => {
        expect(await outcomes([mirrorRow(502, 5)])).toEqual(['created'])
        expect(
            await outcomes([mirrorRow(502, 4, { sensitive_config: { access_token: OLDER_ACCESS_TOKEN } })], {
                force: true,
            })
        ).toEqual(['stale'])

        expect(await resolveAccessToken(502)).toBe(ACCESS_TOKEN)
        expect(await stored(502)).toMatchObject({ source_version: '5', version: 1 })
    })

    it('deletes, keeps the tombstone, and tombstones an unknown id only when asked', async () => {
        expect(await outcomes([mirrorRow(503, 1)])).toEqual(['created'])
        // A delete with an older version still wins, and the stored version does not go down.
        expect(await outcomes([{ ...deleteRow(503, false), source_version: 0 }])).toEqual(['deleted'])
        expect(await stored(503)).toMatchObject({ secret_id: null, version: 2, source_version: '1' })
        expect((await stored(503)).deleted_at).not.toBeNull()
        expect(await outcomes([mirrorRow(503, 9)])).toEqual(['stale'])
        expect(await outcomes([deleteRow(503, true)])).toEqual(['unchanged'])

        expect(await outcomes([deleteRow(504, true), deleteRow(505, false)])).toEqual(['deleted', 'absent'])
        expect(await stored(504)).toMatchObject({ owner_id: String(TEAM_A), secret_id: null })
        expect((await stored(504)).deleted_at).not.toBeNull()
        expect(await stored(505)).toBeUndefined()
        expect(await outcomes([mirrorRow(504, 1)])).toEqual(['stale'])

        const rows = (await auditRows()).filter((row) => row.operation === 'mirror')
        expect(rows.map((row) => row.outcome).sort()).toEqual(['created', 'deleted', 'deleted'])
    })

    it("answers owner_mismatch for another team's legacy id and writes nothing", async () => {
        expect(await outcomes([mirrorRow(506, 1)])).toEqual(['created'])
        const res = await mirror([mirrorRow(506, 2)], { team: TEAM_B })
        expect(res.json.results).toEqual([{ legacy_id: 506, outcome: 'owner_mismatch' }])
        expect(await outcomes([deleteRow(506, false)], { team: TEAM_B })).toEqual(['owner_mismatch'])

        expect(await stored(506)).toMatchObject({ owner_id: String(TEAM_A), source_version: '1', version: 1 })
        expect((await stored(506)).deleted_at).toBeNull()
        const rows = (await auditRows()).filter((row) => row.operation === 'mirror')
        expect(rows.map((row) => row.owner_id)).toEqual([String(TEAM_A)])
    })

    it('answers conflict with the legacy id that holds the same (kind, external id)', async () => {
        expect(await outcomes([mirrorRow(507, 1, { integration_id: 'shared' })])).toEqual(['created'])
        const res = await mirror([
            mirrorRow(508, 1, { integration_id: 'shared' }),
            mirrorRow(509, 1, { auth_type: 'magic' }),
            mirrorRow(510, 1),
        ])
        expect(res.status).toBe(200)
        expect(res.json.results).toEqual([
            { legacy_id: 508, outcome: 'conflict', conflicting_legacy_id: 507 },
            { legacy_id: 509, outcome: 'rejected', code: 'unsupported_auth_type' },
            { legacy_id: 510, outcome: 'created', id: expect.any(String) },
        ])
        expect(await stored(508)).toBeUndefined()
    })

    it('stores legacy_unreadable_keys, so resolve answers unreadable_secret', async () => {
        expect(
            await outcomes([mirrorRow(511, 1, { sensitive_config: {}, legacy_unreadable_keys: ['access_token'] })])
        ).toEqual(['created'])
        expect(await resolveAccessToken(511)).toMatchObject({
            code: 'unreadable_secret',
            details: { keys: ['access_token'] },
        })
        const rows = (await auditRows()).filter((row) => row.operation === 'mirror')
        expect(rows.map((row) => row.fields)).toEqual([['access_token']])
    })

    it('removes the old secret when a newer row has an empty secret', async () => {
        expect(await outcomes([mirrorRow(515, 1)])).toEqual(['created'])
        expect(await outcomes([mirrorRow(515, 2, { sensitive_config: {} })])).toEqual(['updated'])

        expect(await stored(515)).toMatchObject({ secret_id: null, source_version: '2' })
        const res = await call('POST', '/resolve', { body: { refs: ['515'] } })
        expect(res.json.records['515'].credentials).toEqual({})
        expect(res.text).not.toContain(ACCESS_TOKEN)
    })

    describe('a concurrent writer between the lookup and the write', () => {
        // Commits on another connection, so the mirror's own INSERT or UPDATE hits a unique violation.
        async function commitRow(legacyId: number, externalId: string): Promise<void> {
            const inserted = await insertIntegration(pool, {
                owner: { type: 'team', id: TEAM_A },
                kind: 'hubspot',
                externalId,
                authType: 'oauth',
                legacyId,
            })
            expect(inserted.status).toBe('ok')
        }

        it('retries once and writes over the row that won the first race', async () => {
            const target = buildApp(kms, undefined, 0, async (legacyId, attempt) => {
                if (attempt === 0) {
                    await commitRow(legacyId, `portal-${legacyId}-concurrent`)
                }
            })

            const res = await mirror([mirrorRow(516, 1)], { target })

            expect(res.json.results).toEqual([{ legacy_id: 516, outcome: 'updated', id: expect.any(String) }])
            expect(await stored(516)).toMatchObject({ source_version: '1', owner_id: String(TEAM_A) })
            expect(await resolveAccessToken(516)).toBe(ACCESS_TOKEN)
        })

        it('answers a retryable conflict for a row that loses twice, and the other rows still write', async () => {
            const target = buildApp(kms, undefined, 0, async (legacyId, attempt) => {
                if (legacyId !== 517) {
                    return
                }
                // The first attempt loses the legacy id, the retry loses the external id.
                await (attempt === 0 ? commitRow(517, 'portal-517-concurrent') : commitRow(9517, 'portal-517'))
            })

            const res = await mirror([mirrorRow(517, 1), mirrorRow(518, 1)], { target })

            expect(res.status).toBe(200)
            expect(res.json.results).toEqual([
                { legacy_id: 517, outcome: 'conflict', code: 'concurrent_write' },
                { legacy_id: 518, outcome: 'created', id: expect.any(String) },
            ])
            expect(await stored(517)).toMatchObject({ source_version: null, secret_id: null })
            const raced = logLines
                .map((line) => JSON.parse(line))
                .filter((line) => line.event === 'integrations:mirror_row_changed')
                .map((line) => [line.fields.legacyId, line.fields.reason])
            expect(raced).toEqual([
                [517, 'legacy_id_taken'],
                [517, 'key_taken'],
            ])
        })
    })

    it('stores no secret row for an empty blob with no unreadable keys', async () => {
        expect(await outcomes([mirrorRow(512, 1, { sensitive_config: {} })])).toEqual(['created'])
        expect(await stored(512)).toMatchObject({ secret_id: null })
    })

    it.each([
        ['web', WEB],
        ['cdp', CDP],
    ])('refuses a %s token with forbidden_op', async (_name, deployment) => {
        const res = await mirror([mirrorRow(513, 1)], { deployment })
        expect(res.status).toBe(403)
        expect(res.json.error.code).toBe('forbidden_op')
        expect(await stored(513)).toBeUndefined()
    })

    it('answers kms_unavailable for the whole request when KMS is down', async () => {
        const down: Kms = {
            provider: 'local',
            generateDataKey: () => Promise.reject(new KmsError('unavailable', 'KMS did not answer')),
            decrypt: () => Promise.reject(new KmsError('unavailable', 'KMS did not answer')),
            rewrap: () => Promise.reject(new KmsError('unavailable', 'KMS did not answer')),
        }
        const res = await mirror([mirrorRow(514, 1)], { target: buildApp(down) })
        expect(res.status).toBe(503)
        expect(res.json.error.code).toBe('kms_unavailable')
    })

    it('accepts the committed golden request as-is', async () => {
        const fixture = readFileSync(join(import.meta.dirname, '../fixtures/mirror-request.json'), 'utf8')
        const res = await call('PUT', '/mirror', { deployment: CELERY, ops: ['mirror'], body: fixture })
        expect(res.status).toBe(200)
        expect(res.json.results.map((result: { outcome: string }) => result.outcome)).toEqual([
            'created',
            'created',
            'deleted',
            'absent',
        ])
    })

    describe('purge', () => {
        async function purge(body: Record<string, unknown>, opts: CallOptions = {}): Promise<CallResult> {
            return call('POST', '/mirror/purge', {
                deployment: CELERY,
                team: null,
                ops: ['mirror_purge'],
                kinds: ['hubspot'],
                ...opts,
                body: { kind: 'hubspot', ...body },
            })
        }

        async function legacyIds(): Promise<number[]> {
            const result = await pool.query('SELECT legacy_id FROM integrations WHERE legacy_id IS NOT NULL ORDER BY 1')
            return result.rows.map((row) => Number(row.legacy_id))
        }

        async function purgeAudit() {
            return (await auditRows()).filter((row) => row.operation === 'mirror_purge')
        }

        it('hard-deletes the mirrored rows and tombstones of the kind, and nothing else', async () => {
            expect(
                await outcomes([
                    mirrorRow(601, 3),
                    mirrorRow(602, 1, { kind: 'salesforce' }),
                    deleteRow(603, true),
                    mirrorRow(604, 1, { is_source_row: true }),
                ])
            ).toEqual(['created', 'created', 'deleted', 'created'])
            expect(await outcomes([mirrorRow(605, 2)], { team: TEAM_B })).toEqual(['created'])
            const serviceCreated = await create({ integration_id: 'service-made' })
            // A legacy id without a source version: the service wrote it, not the mirror.
            await insertIntegration(pool, {
                owner: { type: 'team', id: TEAM_A },
                kind: 'hubspot',
                externalId: 'legacy-not-mirrored',
                authType: 'oauth',
                legacyId: 606,
            })
            await audit.flush()
            const auditBefore = (await auditRows()).length

            const res = await purge({})

            expect(res.status).toBe(200)
            expect(res.json).toEqual({ purged: 4, legacy_ids: [601, 603, 604, 605], next_after_legacy_id: null })
            expect(await legacyIds()).toEqual([602, 606])
            const kept = await pool.query('SELECT id FROM integrations ORDER BY legacy_id NULLS LAST')
            expect(kept.rows.map((row) => row.id)).toEqual([expect.any(String), expect.any(String), serviceCreated.id])
            const secretCount = await pool.query('SELECT count(*)::int AS n FROM integration_secrets')
            // The secrets of the salesforce row and the service-created row. 606 has none.
            expect(secretCount.rows[0].n).toBe(2)

            // Every audit row from before the purge is still there, plus one per purged row.
            const after = await auditRows()
            expect(after.length).toBe(auditBefore + 4)
            expect(await purgeAudit()).toEqual(
                [
                    [601, 3, TEAM_A],
                    [603, 0, TEAM_A],
                    [604, 1, TEAM_A],
                    [605, 2, TEAM_B],
                ].map(([legacyId, sourceVersion, team]) => ({
                    operation: 'mirror_purge',
                    outcome: 'purged',
                    owner_id: String(team),
                    fields: [],
                    details: { legacy_id: legacyId, source_version: sourceVersion },
                }))
            )

            // The tombstone is gone, so a new backfill starts clean.
            expect(await outcomes([mirrorRow(603, 1), mirrorRow(601, 1)], { origin: 'backfill' })).toEqual([
                'created',
                'created',
            ])
        })

        it('pages by legacy id, and a dry run lists the page without a change', async () => {
            expect(await outcomes([mirrorRow(611, 1), mirrorRow(612, 1), mirrorRow(613, 1)])).toEqual([
                'created',
                'created',
                'created',
            ])

            const first = await purge({ limit: 2, dry_run: true })
            expect(first.json).toEqual({ purged: 0, legacy_ids: [611, 612], next_after_legacy_id: 612 })
            const second = await purge({ limit: 2, dry_run: true, after_legacy_id: 612 })
            expect(second.json).toEqual({ purged: 0, legacy_ids: [613], next_after_legacy_id: null })
            expect(await legacyIds()).toEqual([611, 612, 613])
            expect(await purgeAudit()).toEqual([
                expect.objectContaining({ outcome: 'dry_run', details: expect.objectContaining({ matched: 2 }) }),
                expect.objectContaining({ outcome: 'dry_run', details: expect.objectContaining({ matched: 1 }) }),
            ])

            expect((await purge({ limit: 2, after_legacy_id: 611 })).json).toEqual({
                purged: 2,
                legacy_ids: [612, 613],
                next_after_legacy_id: 613,
            })
            expect(await legacyIds()).toEqual([611])
        })

        it('purges only the teams in team_ids', async () => {
            expect(await outcomes([mirrorRow(621, 1)])).toEqual(['created'])
            expect(await outcomes([mirrorRow(622, 1)], { team: TEAM_B })).toEqual(['created'])
            expect(await outcomes([mirrorRow(623, 1)], { team: TEAM_C })).toEqual(['created'])

            const res = await purge({ team_ids: [TEAM_B, TEAM_C] })

            expect(res.json.legacy_ids).toEqual([622, 623])
            expect(await legacyIds()).toEqual([621])
        })

        it.each([
            ['web', { deployment: WEB }, 'forbidden_op'],
            ['cdp', { deployment: CDP }, 'forbidden_op'],
            ['a kind outside the claim', { kinds: ['salesforce'] }, 'forbidden_kind'],
        ] as [string, CallOptions, string][])('refuses %s', async (_name, opts, code) => {
            expect(await outcomes([mirrorRow(631, 1)])).toEqual(['created'])

            const res = await purge({}, opts)

            expect(res.status).toBe(403)
            expect(res.json.error.code).toBe(code)
            expect(await legacyIds()).toEqual([631])
        })

        it.each([
            ['a limit over 500', { limit: 501 }],
            ['more than 1000 team ids', { team_ids: Array.from({ length: 1001 }, (_, i) => i + 1) }],
        ])('rejects %s', async (_name, body) => {
            const res = await purge(body)
            expect(res.status).toBe(400)
            expect(res.json.error.code).toBe('validation')
        })
    })
})

describe('mirror digests', () => {
    interface WireParts {
        config: Record<string, unknown>
        errors: string
        external_id: string | null
        sensitive_config: Record<string, unknown>
        unreadable_keys: string[]
    }
    interface PartsVector {
        name: string
        parts: WireParts
        salt_b64: string
        digest: string
    }

    const VECTORS = (
        JSON.parse(readFileSync(join(import.meta.dirname, '../fixtures/content-digest-vectors.json'), 'utf8')) as {
            name: string
            parts?: WireParts
        }[]
    ).filter((vector): vector is PartsVector => vector.parts !== undefined)

    function vector(name: string): PartsVector {
        const found = VECTORS.find((v) => v.name === name)
        expect(found, name).toBeDefined()
        return found!
    }

    const SALT = vector('parts full').salt_b64

    function mirrorRow(legacyId: number, sourceVersion: number, overrides: Record<string, unknown> = {}) {
        return {
            legacy_id: legacyId,
            deleted: false,
            source_version: sourceVersion,
            kind: 'hubspot',
            integration_id: `portal-${legacyId}`,
            auth_type: 'oauth',
            is_source_row: false,
            config: { region: 'us' },
            sensitive_config: { access_token: ACCESS_TOKEN, refresh_token: REFRESH_TOKEN },
            legacy_unreadable_keys: [],
            errors: '',
            created_by_id: 5,
            created_at: '2024-01-01T00:00:00.123456+00:00',
            ...overrides,
        }
    }

    function vectorRow(legacyId: number, parts: WireParts) {
        return mirrorRow(legacyId, 1, {
            config: parts.config,
            errors: parts.errors,
            integration_id: parts.external_id,
            sensitive_config: parts.sensitive_config,
            legacy_unreadable_keys: parts.unreadable_keys,
        })
    }

    async function mirror(rows: unknown[], team = TEAM_A): Promise<void> {
        const res = await call('PUT', '/mirror', {
            deployment: CELERY,
            ops: ['mirror'],
            team,
            body: { origin: 'backfill', force: false, rows },
        })
        expect(res.status).toBe(200)
        for (const result of res.json.results) {
            expect(['created', 'deleted']).toContain(result.outcome)
        }
    }

    async function digests(body: Record<string, unknown>, opts: CallOptions = {}): Promise<CallResult> {
        return call('POST', '/mirror/digests', {
            deployment: CELERY,
            team: null,
            ops: ['reconcile'],
            kinds: ['hubspot'],
            ...opts,
            body: { kind: 'hubspot', salt: SALT, ...body },
        })
    }

    async function page(body: Record<string, unknown>, opts: CallOptions = {}): Promise<any> {
        const res = await digests(body, opts)
        expect(res.status).toBe(200)
        return res.json
    }

    function ids(json: any): number[] {
        return json.results.map((result: { legacy_id: number }) => result.legacy_id)
    }

    async function digestCount(outcome: string): Promise<number> {
        const metric = await register.getSingleMetric('credentials_service_integration_mirror_digest_rows_total')?.get()
        return metric?.values.find((v) => v.labels['outcome'] === outcome)?.value ?? 0
    }

    it('pages by legacy id across teams, only over mirrored rows of the kind', async () => {
        await mirror([mirrorRow(601, 3), mirrorRow(603, 1), mirrorRow(605, 1)])
        await mirror([mirrorRow(602, 1, { created_by_id: null }), mirrorRow(604, 7)], TEAM_B)
        await mirror([mirrorRow(606, 1, { kind: 'slack' })])
        // Not written by the mirror: no source version.
        await insertIntegration(pool, {
            owner: { type: 'team', id: TEAM_A },
            kind: 'hubspot',
            externalId: 'portal-600',
            authType: 'oauth',
            legacyId: 600,
        })
        await create({ integration_id: 'portal-native' })

        const first = await page({ limit: 2 })
        expect(ids(first)).toEqual([601, 602])
        expect(first.next_after_legacy_id).toBe(602)
        expect(first.results[0]).toEqual({
            legacy_id: 601,
            team_id: TEAM_A,
            kind: 'hubspot',
            deleted: false,
            source_version: 3,
            created_by_id: 5,
            digest: expect.stringMatching(/^[0-9a-f]{64}$/),
            digest_error: null,
        })
        expect(first.results[1]).toMatchObject({ team_id: TEAM_B, created_by_id: null })

        const second = await page({ limit: 2, after_legacy_id: 602 })
        expect(ids(second)).toEqual([603, 604])
        expect(second.next_after_legacy_id).toBe(604)
        expect(second.results[1]).toMatchObject({ team_id: TEAM_B, source_version: 7 })

        const last = await page({ limit: 2, after_legacy_id: 604 })
        expect(ids(last)).toEqual([605])
        expect(last.next_after_legacy_id).toBeNull()

        // A page that ends exactly on the last row has no next page.
        const exact = await page({ limit: 5 })
        expect(ids(exact)).toEqual([601, 602, 603, 604, 605])
        expect(exact.next_after_legacy_id).toBeNull()

        expect(await page({ after_legacy_id: 605 })).toEqual({ results: [], next_after_legacy_id: null })
    })

    it('returns exactly the named rows in legacy_ids mode', async () => {
        await mirror([mirrorRow(611, 1), mirrorRow(612, 1), mirrorRow(613, 1, { kind: 'slack' })])
        await insertIntegration(pool, {
            owner: { type: 'team', id: TEAM_A },
            kind: 'hubspot',
            externalId: 'portal-614',
            authType: 'oauth',
            legacyId: 614,
        })

        const json = await page({ legacy_ids: [612, 9999, 613, 614, 611], limit: 1 })

        expect(ids(json)).toEqual([611, 612])
        expect(json.next_after_legacy_id).toBeNull()
        expect(json.results[0].digest).toBe((await page({})).results[0].digest)
    })

    it('keeps page order and cursors across digest batches', async () => {
        const rowIds = Array.from({ length: 20 }, (_, i) => 801 + i)
        await mirror(rowIds.map((id) => mirrorRow(id, 1)))
        await pool.query(
            `UPDATE integrations SET config = jsonb_build_object('large', repeat('x', 800000))
             WHERE legacy_id = ANY($1::bigint[])`,
            [rowIds.slice(0, 3)]
        )

        const first = await page({ limit: 19 })
        expect(ids(first)).toEqual(rowIds.slice(0, 19))
        expect(first.next_after_legacy_id).toBe(819)
        expect(first.results.every((row: { digest: string | null }) => row.digest !== null)).toBe(true)
        expect(ids(await page({ after_legacy_id: 819 }))).toEqual([820])
        expect(ids(await page({ legacy_ids: rowIds.slice().reverse() }))).toEqual(rowIds)
    })

    it('includes tombstones and deleted rows with no digest', async () => {
        await mirror([mirrorRow(621, 1), mirrorRow(622, 1)])
        await mirror([
            { legacy_id: 621, deleted: true, kind: 'hubspot', tombstone: false, source_version: 2 },
            { legacy_id: 623, deleted: true, kind: 'hubspot', tombstone: true, source_version: 4 },
            { legacy_id: 624, deleted: true, kind: 'hubspot', tombstone: true },
        ])

        const json = await page({})

        expect(json.results).toEqual([
            expect.objectContaining({ legacy_id: 621, deleted: true, source_version: 2, digest: null }),
            expect.objectContaining({ legacy_id: 622, deleted: false, digest: expect.any(String) }),
            {
                legacy_id: 623,
                team_id: TEAM_A,
                kind: 'hubspot',
                deleted: true,
                source_version: 4,
                created_by_id: null,
                digest: null,
                digest_error: null,
            },
            expect.objectContaining({ legacy_id: 624, deleted: true, source_version: 0, digest: null }),
        ])
        expect(json.results[0].digest_error).toBeNull()
    })

    it('answers unreadable_secret for a secret that does not decrypt, and digests the other rows', async () => {
        await mirror([mirrorRow(631, 1), mirrorRow(632, 1)])
        await pool.query(
            `UPDATE integration_secrets SET ciphertext = '\\x00'::bytea
             WHERE integration_id = (SELECT id FROM integrations WHERE legacy_id = 631)`
        )
        const before = { unreadable: await digestCount('unreadable_secret'), digest: await digestCount('digest') }

        const json = await page({})

        expect(json.results).toEqual([
            expect.objectContaining({
                legacy_id: 631,
                deleted: false,
                digest: null,
                digest_error: 'unreadable_secret',
            }),
            expect.objectContaining({
                legacy_id: 632,
                digest: expect.stringMatching(/^[0-9a-f]{64}$/),
                digest_error: null,
            }),
        ])
        expect(await digestCount('unreadable_secret')).toBe(before.unreadable + 1)
        expect(await digestCount('digest')).toBe(before.digest + 1)
    })

    // Not 'parts unicode and astral keys': Postgres stores its lone-surrogate unreadable key as U+FFFD.
    it.each(['parts full', 'parts minimal'])(
        'equals the shared vector %j for a row with the same content',
        async (name) => {
            const v = vector(name)
            await mirror([vectorRow(641, v.parts)])

            const json = await page({ salt: v.salt_b64 })

            expect(json.results).toEqual([expect.objectContaining({ legacy_id: 641, digest: v.digest })])
        }
    )

    it('gives a different digest for a different salt', async () => {
        const a = vector('parts salt a')
        const b = vector('parts salt b')
        await mirror([vectorRow(651, a.parts)])

        const withA = (await page({ salt: a.salt_b64 })).results[0].digest
        const withB = (await page({ salt: b.salt_b64 })).results[0].digest

        expect(withA).toBe(a.digest)
        expect(withB).toBe(b.digest)
        expect(withA).not.toBe(withB)
    })

    it('returns no config or secret value', async () => {
        await mirror([mirrorRow(661, 1, { config: { region: 'config-value-marker' }, errors: 'errors-value-marker' })])

        const res = await digests({})

        expect(res.status).toBe(200)
        for (const marker of [
            'config-value-marker',
            'errors-value-marker',
            'portal-661',
            ACCESS_TOKEN,
            REFRESH_TOKEN,
        ]) {
            expect(res.text).not.toContain(marker)
        }
    })

    it.each([
        ['web', { deployment: WEB }, 403, 'forbidden_op'],
        ['cdp', { deployment: CDP }, 403, 'forbidden_op'],
        ['the reverse sync', { deployment: REVERSE_SYNC }, 403, 'forbidden_op'],
        ['a token without the op', { ops: ['list_across_teams'] as IntegrationOp[] }, 403, 'forbidden_op'],
        ['a token for another kind', { kinds: ['slack'] }, 403, 'forbidden_kind'],
        ['a token with no kinds', { kinds: undefined }, 401, 'unauthorized'],
        ['a token with an owner', { team: TEAM_A }, 401, 'unauthorized'],
    ] as [string, CallOptions, number, string][])('refuses %s', async (_label, opts, status, code) => {
        await mirror([mirrorRow(671, 1)])
        const res = await digests({}, opts)
        expect(res.status).toBe(status)
        expect(res.json.error.code).toBe(code)
        expect((await auditRows()).filter((row) => row.operation === 'reconcile')).toEqual([])
    })

    it('returns a validation error for an invalid body', async () => {
        const res = await digests({ limit: 0 })
        expect(res.status).toBe(400)
        expect(res.json.error.code).toBe('validation')
    })

    it('writes one audit row per page, with field names and no values', async () => {
        await mirror([mirrorRow(681, 1), mirrorRow(682, 1, { legacy_unreadable_keys: ['client_secret'] })])
        await mirror([mirrorRow(683, 1)], TEAM_B)

        await page({ limit: 2 })
        await page({ limit: 2, after_legacy_id: 682 })
        await page({ legacy_ids: [683] })

        // Two requests can share an occurred_at millisecond, so compare the rows sorted by content.
        const rows = (await auditRows())
            .filter((row) => row.operation === 'reconcile')
            .map((row: any) => [row.outcome, row.owner_id, row.fields, row.details])
            .sort((a, b) =>
                `${a[3].mode}-${a[3].first_legacy_id}`.localeCompare(`${b[3].mode}-${b[3].first_legacy_id}`)
            )
        expect(rows).toEqual([
            [
                'ok',
                null,
                ['access_token', 'refresh_token'],
                {
                    kind: 'hubspot',
                    mode: 'legacy_ids',
                    rows: 1,
                    first_legacy_id: 683,
                    last_legacy_id: 683,
                    legacy_ids: [683],
                },
            ],
            [
                'ok',
                null,
                ['access_token', 'client_secret', 'refresh_token'],
                { kind: 'hubspot', mode: 'page', rows: 2, first_legacy_id: 681, last_legacy_id: 682 },
            ],
            [
                'ok',
                null,
                ['access_token', 'refresh_token'],
                { kind: 'hubspot', mode: 'page', rows: 1, first_legacy_id: 683, last_legacy_id: 683 },
            ],
        ])
        const logged = logLines
            .map((line) => JSON.parse(line))
            .filter((line) => line.event === 'integrations:audited' && line.fields.operation === 'reconcile')
        expect(logged).toHaveLength(3)
        expect(logged[0].fields).toMatchObject({ deployment: CELERY, owner_id: null, kind: 'hubspot' })
    })

    it('answers kms_unavailable for the whole page when KMS is down', async () => {
        await mirror([mirrorRow(691, 1)])
        const unavailable = (): Promise<never> => Promise.reject(new KmsError('unavailable', 'KMS did not answer'))
        const down: Kms = { provider: 'local', generateDataKey: unavailable, decrypt: unavailable, rewrap: unavailable }
        const res = await digests({}, { target: buildApp(down) })
        expect(res.status).toBe(503)
        expect(res.json.error.code).toBe('kms_unavailable')
        expect((await auditRows()).filter((row) => row.operation === 'reconcile')).toEqual([])
    })

    it('records the returned identities for exact selections with the same endpoints', async () => {
        await mirror([mirrorRow(701, 1), mirrorRow(702, 1), mirrorRow(703, 1), mirrorRow(704, 1)])
        await page({ legacy_ids: [701, 702, 704] })
        await page({ legacy_ids: [701, 703, 704] })

        const selections = (await auditRows())
            .filter((row) => row.operation === 'reconcile')
            .map((row) => row.details.legacy_ids)
        expect(selections).toEqual(
            expect.arrayContaining([
                [701, 702, 704],
                [701, 703, 704],
            ])
        )
    })

    it('digests warehouse source rows for the Celery worker', async () => {
        await mirror([mirrorRow(695, 1, { is_source_row: true }), mirrorRow(696, 1)])

        const json = await page({})

        expect(ids(json)).toEqual([695, 696])
        expect(json.results[0].digest).toMatch(/^[0-9a-f]{64}$/)
    })
})
