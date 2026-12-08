import { EncryptedFields } from '~/cdp/utils/encryption-utils'
import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { logger } from '~/common/utils/logger'

import {
    CredentialsServiceErrorKind,
    CredentialsServiceResolveResult,
    CredentialsServiceResolvedRecord,
} from './credentials-service-client'
import { IntegrationSource, IntegrationSourceRecord } from './integration-source'
import { PostgresIntegrationSource } from './postgres-integration-source'
import {
    DUAL_WRITE_FLAG,
    SHADOW_READ_FLAG,
    ShadowFlagValue,
    ShadowIntegrationSource,
    ShadowRowLimiter,
    ShadowTeamIdentity,
    ShadowTokenBucket,
    __testing,
    posthogShadowFlagEvaluator,
} from './shadow-integration-source'

const { shadowReadTotal } = __testing

const ACCESS_TOKEN = 'xoxb-secret-access-token'
const SERVICE_TOKEN = 'xoxb-secret-service-token'
const HIDDEN_SECRET = 'secret-signing-key'

const ON_ALL: ShadowFlagValue = { enabled: true, payload: { kinds: ['*'] } }

function postgresRecord(
    id: number,
    teamId = 1,
    kind = 'slack',
    overrides: Partial<IntegrationSourceRecord['integration']> = {}
): IntegrationSourceRecord {
    return {
        reference: String(id),
        integration: {
            id,
            team_id: teamId,
            kind: kind as IntegrationSourceRecord['integration']['kind'],
            config: { scope: 'chat:write' },
            sensitive_config: { access_token: ACCESS_TOKEN },
            ...overrides,
        },
        decryptFailures: [],
    }
}

function recordsOf(...records: IntegrationSourceRecord[]): Record<string, IntegrationSourceRecord> {
    return Object.fromEntries(records.map((record) => [record.reference, record]))
}

function resolvedFor(record: IntegrationSourceRecord): CredentialsServiceResolvedRecord {
    const { id, team_id, kind, config, sensitive_config } = record.integration
    return {
        record: {
            id: '0f9c4d53-56d5-4c86-9e44-0e4b8a1d5a10',
            legacy_id: id,
            reference: record.reference,
            team_id,
            kind,
            integration_id: null,
            config,
            errors: '',
            created_at: '2024-01-01T00:00:00.000Z',
            created_by_id: null,
            auth_type: kind === 'slack' ? 'oauth' : 'credentials',
            display_name: '',
            is_source_row: false,
            version: 1,
        },
        credentials: sensitive_config,
        expires_at: null,
    }
}

/** A resolve that answers each requested ref with the row Postgres loaded. */
function echoResolve(records: Record<string, IntegrationSourceRecord>) {
    return (_teamId: number, refs: readonly string[]): Promise<CredentialsServiceResolveResult> =>
        Promise.resolve({
            ok: true,
            records: Object.fromEntries(refs.map((ref) => [ref, resolvedFor(records[ref])])),
            missing: [],
            errors: {},
        })
}

async function counts(): Promise<Record<string, number>> {
    const result: Record<string, number> = {}
    for (const { labels, value } of (await shadowReadTotal.get()).values) {
        result[`${labels.kind}/${labels.outcome}`] = value
    }
    return result
}

type Harness = {
    source: ShadowIntegrationSource
    primary: { name: string; load: jest.Mock; loadFromPrimary: jest.Mock }
    resolve: jest.Mock
    evaluateFlags: jest.Mock
    getTeam: jest.Mock
    random: jest.Mock
    flags: { shadow: ShadowFlagValue | undefined; dualWrite: ShadowFlagValue | undefined }
}

function harness(records: Record<string, IntegrationSourceRecord>): Harness {
    const flags: Harness['flags'] = { shadow: ON_ALL, dualWrite: ON_ALL }
    const primary = {
        name: 'postgres',
        load: jest.fn((refs: string[]) =>
            Promise.resolve(Object.fromEntries(refs.filter((ref) => ref in records).map((ref) => [ref, records[ref]])))
        ),
        loadFromPrimary: jest.fn().mockResolvedValue(records),
    }
    const resolve = jest.fn(echoResolve(records))
    const evaluateFlags = jest.fn((_team: ShadowTeamIdentity, _keys: readonly string[]) =>
        Promise.resolve({ [SHADOW_READ_FLAG]: flags.shadow, [DUAL_WRITE_FLAG]: flags.dualWrite })
    )
    const getTeam = jest.fn((teamId: number) =>
        Promise.resolve({ id: teamId, uuid: `uuid-${teamId}`, organizationId: `org-${teamId}` })
    )
    const random = jest.fn(() => 0)
    const source = new ShadowIntegrationSource({
        primary: primary as IntegrationSource,
        client: { isConfigured: () => true, resolve },
        getTeam,
        evaluateFlags,
        now: () => Date.now(),
        random,
    })
    return { source, primary, resolve, evaluateFlags, getTeam, random, flags }
}

describe('ShadowIntegrationSource', () => {
    const unhandled = jest.fn()

    beforeAll(() => {
        process.on('unhandledRejection', unhandled)
    })

    afterAll(() => {
        process.off('unhandledRejection', unhandled)
    })

    beforeEach(() => {
        jest.useFakeTimers()
        jest.setSystemTime(new Date('2026-01-01T00:00:00Z'))
        shadowReadTotal.reset()
        unhandled.mockClear()
        jest.spyOn(logger, 'warn').mockImplementation(() => undefined)
    })

    afterEach(() => {
        jest.useRealTimers()
        jest.restoreAllMocks()
    })

    describe('load path', () => {
        const errorKinds: [CredentialsServiceErrorKind, string][] = [
            ['forbidden', 'forbidden'],
            ['unavailable', 'unavailable'],
            ['timeout', 'unavailable'],
            ['network_error', 'unavailable'],
            ['rate_limited', 'unavailable'],
            ['not_configured', 'error'],
            ['unauthorized', 'error'],
            ['not_found', 'error'],
            ['conflict', 'error'],
            ['invalid_request', 'error'],
            ['bad_response', 'error'],
            ['unexpected_status', 'error'],
            ['response_too_large', 'error'],
        ]

        it.each<[string, () => Promise<CredentialsServiceResolveResult>, Record<string, number>]>([
            ['rejects', () => Promise.reject(new Error(ACCESS_TOKEN)), { 'slack/error': 1 }],
            [
                'throws',
                () => {
                    throw new RangeError('too many refs')
                },
                { 'slack/error': 1 },
            ],
            ...errorKinds.map(
                ([kind, outcome]): [string, () => Promise<CredentialsServiceResolveResult>, Record<string, number>] => [
                    `returns ${kind}`,
                    () => Promise.resolve({ ok: false, error: { kind, status: null, code: null } }),
                    { [`slack/${outcome}`]: 1 },
                ]
            ),
        ])('returns the Postgres result when the client %s', async (_name, resolveImpl, expected) => {
            const records = recordsOf(postgresRecord(7))
            const h = harness(records)
            h.resolve.mockImplementation(resolveImpl)

            const result = await h.source.load(['7'])
            await h.source.settled()

            expect(result).toBe(await h.primary.load.mock.results[0].value)
            expect(await counts()).toEqual(expected)
            expect(unhandled).not.toHaveBeenCalled()
        })

        it('resolves load while resolve still hangs', async () => {
            const records = recordsOf(postgresRecord(7))
            const h = harness(records)
            h.resolve.mockImplementation(() => new Promise(() => undefined))

            const result = await h.source.load(['7'])
            await jest.advanceTimersByTimeAsync(60_000)

            expect(result).toBe(await h.primary.load.mock.results[0].value)
            expect(h.resolve).toHaveBeenCalledTimes(1)
            expect(await counts()).toEqual({})
        })

        it('rethrows the Postgres error and makes no service call', async () => {
            const h = harness({})
            h.primary.load.mockRejectedValue(new Error('postgres down'))

            await expect(h.source.load(['7'])).rejects.toThrow('postgres down')
            await h.source.settled()

            expect(h.resolve).not.toHaveBeenCalled()
            expect(h.evaluateFlags).not.toHaveBeenCalled()
        })

        it('reads loadFromPrimary from the primary with no shadow work', async () => {
            const records = recordsOf(postgresRecord(7))
            const h = harness(records)

            const result = await h.source.loadFromPrimary(['7'])
            await h.source.settled()

            expect(result).toBe(await h.primary.loadFromPrimary.mock.results[0].value)
            expect(h.evaluateFlags).not.toHaveBeenCalled()
        })

        it('does no shadow work when the client is not configured', async () => {
            const records = recordsOf(postgresRecord(7))
            const h = harness(records)
            const source = new ShadowIntegrationSource({
                primary: h.primary as IntegrationSource,
                client: { isConfigured: () => false, resolve: h.resolve },
                getTeam: h.getTeam,
                evaluateFlags: h.evaluateFlags,
            })

            expect(await source.load(['7'])).toBe(await h.primary.load.mock.results[0].value)
            await source.settled()

            expect(h.evaluateFlags).not.toHaveBeenCalled()
            expect(h.resolve).not.toHaveBeenCalled()
        })

        it('compares a copy, so a caller that changes the result cannot change the compare', async () => {
            const records = recordsOf(postgresRecord(7))
            const h = harness(recordsOf(postgresRecord(7)))
            h.primary.load.mockResolvedValue(records)

            const result = await h.source.load(['7'])
            result['7'].integration.sensitive_config.access_token = 'changed'
            await h.source.settled()

            expect(await counts()).toEqual({ 'slack/match': 1 })
        })
    })

    describe('grouping', () => {
        it('sends one resolve per team with its own refs', async () => {
            const records = recordsOf(postgresRecord(1, 10), postgresRecord(2, 20), postgresRecord(3, 10))
            const h = harness(records)

            await h.source.load(['1', '2', '3'])
            await h.source.settled()

            expect(h.resolve.mock.calls.map(([teamId, refs]) => [teamId, [...refs].sort()]).sort()).toEqual([
                [10, ['1', '3']],
                [20, ['2']],
            ])
            expect(await counts()).toEqual({ 'slack/match': 3 })
        })

        it('sends at most 200 refs and counts nothing for the rest', async () => {
            const overflow = postgresRecord(201)
            Object.defineProperty(overflow.integration, 'sensitive_config', {
                get: () => {
                    throw new Error('Shadow copied an overflow record')
                },
            })
            const records = recordsOf(...Array.from({ length: 200 }, (_, i) => postgresRecord(i + 1)), overflow)
            const h = harness(records)

            await h.source.load(Object.keys(records))
            await h.source.settled()

            expect(h.resolve).toHaveBeenCalledTimes(1)
            expect(h.resolve.mock.calls[0][1]).toHaveLength(200)
            expect(await counts()).toEqual({ 'slack/match': 200 })
        })
    })

    describe('flag gate', () => {
        it.each<[string, ShadowFlagValue | undefined, ShadowFlagValue | undefined, number, Record<string, number>]>([
            ['both flags hold every kind', ON_ALL, ON_ALL, 0, { 'slack/match': 1 }],
            ['the shadow flag has no evaluation', undefined, ON_ALL, 0, {}],
            ['the shadow flag is off with a payload', { enabled: false, payload: { kinds: ['*'] } }, ON_ALL, 0, {}],
            ['the shadow payload lacks the kind', { enabled: true, payload: { kinds: ['email'] } }, ON_ALL, 0, {}],
            [
                'the shadow payload names the kind',
                { enabled: true, payload: { kinds: ['slack'] } },
                ON_ALL,
                0,
                { 'slack/match': 1 },
            ],
            [
                'the shadow payload is a JSON string',
                { enabled: true, payload: '{"kinds": ["slack"]}' },
                ON_ALL,
                0,
                { 'slack/match': 1 },
            ],
            ['the shadow payload is not JSON', { enabled: true, payload: '{kinds' }, ON_ALL, 0, {}],
            ['the shadow payload has an empty kind', { enabled: true, payload: { kinds: [''] } }, ON_ALL, 0, {}],
            [
                'the dual-write flag is off',
                ON_ALL,
                { enabled: false, payload: { kinds: ['*'] } },
                0,
                { 'slack/dual_write_off': 1 },
            ],
            ['the dual-write flag has no evaluation', ON_ALL, undefined, 0, { 'slack/dual_write_off': 1 }],
            [
                'the dual-write payload lacks the kind',
                ON_ALL,
                { enabled: true, payload: { kinds: ['email'] } },
                0,
                { 'slack/dual_write_off': 1 },
            ],
            [
                'sample_percent 0 is malformed',
                { enabled: true, payload: { kinds: ['*'], sample_percent: 0 } },
                ON_ALL,
                0,
                {},
            ],
            [
                'sample_percent above 100 is malformed',
                { enabled: true, payload: { kinds: ['*'], sample_percent: 101 } },
                ON_ALL,
                0,
                {},
            ],
            [
                'sample_percent as a string is malformed',
                { enabled: true, payload: { kinds: ['*'], sample_percent: '50' } },
                ON_ALL,
                0,
                {},
            ],
            [
                'sample_percent null is malformed',
                { enabled: true, payload: { kinds: ['*'], sample_percent: null } },
                ON_ALL,
                0,
                {},
            ],
            [
                'sample_percent 100 samples the highest draw',
                { enabled: true, payload: { kinds: ['*'], sample_percent: 100 } },
                ON_ALL,
                0.9999,
                { 'slack/match': 1 },
            ],
            [
                'sample_percent 1 samples a low draw',
                { enabled: true, payload: { kinds: ['*'], sample_percent: 1 } },
                ON_ALL,
                0.0099,
                { 'slack/match': 1 },
            ],
            [
                'sample_percent 1 skips a draw at the edge',
                { enabled: true, payload: { kinds: ['*'], sample_percent: 1 } },
                ON_ALL,
                0.01,
                {},
            ],
            [
                'sample_percent 50 skips the upper half',
                { enabled: true, payload: { kinds: ['*'], sample_percent: 50 } },
                ON_ALL,
                0.5,
                {},
            ],
        ])('%s', async (_name, shadow, dualWrite, draw, expected) => {
            const records = recordsOf(postgresRecord(7))
            const h = harness(records)
            h.flags.shadow = shadow
            h.flags.dualWrite = dualWrite
            h.random.mockReturnValue(draw)

            await h.source.load(['7'])
            await h.source.settled()

            expect(await counts()).toEqual(expected)
            expect(h.resolve).toHaveBeenCalledTimes(expected['slack/match'] ? 1 : 0)
        })

        it.each<[string, string, Record<string, string>]>([
            ['with the region', 'EU', { team_id: '42', region: 'EU' }],
            ['with no region when it is empty', '', { team_id: '42' }],
        ])('evaluates both flags in one call with the rollout inputs %s', async (_name, region, personProperties) => {
            const evaluateFlags = jest.fn((_distinctId: string, _options: Record<string, unknown>) =>
                Promise.resolve({
                    getFlag: (key: string) => (key === SHADOW_READ_FLAG ? true : undefined),
                    getFlagPayload: (key: string) => (key === SHADOW_READ_FLAG ? { kinds: ['slack'] } : undefined),
                })
            )
            const evaluator = posthogShadowFlagEvaluator(region, { evaluateFlags } as any)

            const flags = await evaluator({ id: 42, uuid: 'team-uuid', organizationId: 'org-uuid' }, [
                SHADOW_READ_FLAG,
                DUAL_WRITE_FLAG,
            ])

            expect(flags).toEqual({
                [SHADOW_READ_FLAG]: { enabled: true, payload: { kinds: ['slack'] } },
                [DUAL_WRITE_FLAG]: undefined,
            })
            expect(evaluateFlags.mock.calls).toEqual([
                [
                    'team-uuid',
                    {
                        groups: { organization: 'org-uuid', project: '42' },
                        personProperties,
                        groupProperties: { organization: { id: 'org-uuid' }, project: { id: '42' } },
                        flagKeys: [SHADOW_READ_FLAG, DUAL_WRITE_FLAG],
                        disableGeoip: true,
                    },
                ],
            ])
        })

        it('keeps the evaluated flags for 60 seconds per team', async () => {
            const cachedOff = postgresRecord(2)
            Object.defineProperty(cachedOff.integration, 'sensitive_config', {
                get: () => {
                    throw new Error('Shadow copied a record for a team with flags off')
                },
            })
            const records = recordsOf(postgresRecord(1), cachedOff, postgresRecord(3))
            const h = harness(records)
            h.flags.shadow = undefined

            await h.source.load(['1'])
            await h.source.settled()
            h.flags.shadow = ON_ALL
            jest.advanceTimersByTime(59_999)
            await h.source.load(['2'])
            await h.source.settled()

            expect(await counts()).toEqual({})
            expect(logger.warn).not.toHaveBeenCalled()

            jest.advanceTimersByTime(1)
            await h.source.load(['3'])
            await h.source.settled()

            expect(await counts()).toEqual({ 'slack/match': 1 })
            expect(h.evaluateFlags).toHaveBeenCalledTimes(2)
        })

        it('bounds pending shadow work across loads and accepts new work after it settles', async () => {
            const records = recordsOf(...Array.from({ length: 12 }, (_, i) => postgresRecord(i + 1, i + 1)))
            const h = harness(records)
            const evaluation = Promise.withResolvers<Record<string, ShadowFlagValue>>()
            h.evaluateFlags.mockImplementation(() => evaluation.promise)

            const result = await h.source.load(Object.keys(records))
            await h.source.load(['11', '12'])

            expect(result).toEqual(records)
            expect(h.evaluateFlags.mock.calls.map(([team]) => team.id)).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
            evaluation.resolve({})
            await h.source.settled()

            await h.source.load(['11', '12'])
            await h.source.settled()

            expect(h.evaluateFlags.mock.calls.slice(10).map(([team]) => team.id)).toEqual([11, 12])
        })

        it('shares a flag evaluation that stays pending past the cache lifetime', async () => {
            const h = harness(recordsOf(postgresRecord(1), postgresRecord(2)))
            const evaluation = Promise.withResolvers<Record<string, ShadowFlagValue>>()
            h.evaluateFlags.mockImplementation(() => evaluation.promise)

            await h.source.load(['1'])
            jest.advanceTimersByTime(60_000)
            await h.source.load(['2'])

            evaluation.resolve({ [SHADOW_READ_FLAG]: ON_ALL, [DUAL_WRITE_FLAG]: ON_ALL })
            await h.source.settled()

            expect(h.evaluateFlags).toHaveBeenCalledTimes(1)
            expect(await counts()).toEqual({ 'slack/match': 2 })
        })

        it.each<[string, (h: Harness) => void]>([
            ['the flag evaluation throws', (h) => h.evaluateFlags.mockRejectedValue(new Error('flags down'))],
            ['the team lookup throws', (h) => h.getTeam.mockRejectedValue(new Error('db down'))],
            ['the team does not exist', (h) => h.getTeam.mockResolvedValue(null)],
        ])('treats the team as off and caches it when %s', async (_name, breakIt) => {
            const records = recordsOf(postgresRecord(1), postgresRecord(2))
            const h = harness(records)
            breakIt(h)

            await h.source.load(['1'])
            await h.source.settled()
            await h.source.load(['2'])
            await h.source.settled()

            expect(await counts()).toEqual({})
            expect(h.getTeam).toHaveBeenCalledTimes(1)
            expect(h.resolve).not.toHaveBeenCalled()
        })
    })

    describe('outcomes', () => {
        it.each([
            [8, 'service_behind'],
            [10, 'service_ahead'],
        ])('compares service version %s with the Postgres row version', async (sourceVersion, outcome) => {
            const record = postgresRecord(7, 1, 'slack', { sensitive_config: {} })
            const postgres = {
                query: (_use: PostgresUse, sql: string) =>
                    Promise.resolve({
                        rows: [{ ...record.integration, ...(sql.includes('row_version') ? { row_version: '9' } : {}) }],
                    }),
            } as unknown as PostgresRouter
            const h = harness(recordsOf(record))
            const resolved = resolvedFor(record)
            resolved.record.source_version = sourceVersion
            h.resolve.mockResolvedValue({ ok: true, records: { '7': resolved }, missing: [], errors: {} })
            const source = new ShadowIntegrationSource({
                primary: new PostgresIntegrationSource(postgres, new EncryptedFields('')),
                client: { isConfigured: () => true, resolve: h.resolve },
                getTeam: h.getTeam,
                evaluateFlags: h.evaluateFlags,
            })

            const result = await source.load(['7'])
            await source.settled()

            expect(result['7'].integration).toEqual(record.integration)
            expect(await counts()).toEqual({ [`slack/${outcome}`]: 1 })
        })

        it('counts a lossy number before any service call', async () => {
            const records = recordsOf(postgresRecord(7, 1, 'slack', { config: { id: 2 ** 60 } }))
            const h = harness(records)

            await h.source.load(['7'])
            await h.source.settled()

            expect(await counts()).toEqual({ 'slack/excluded_lossy_number': 1 })
            expect(h.resolve).not.toHaveBeenCalled()
        })

        it.each<[string, ShadowFlagValue, Record<string, number>]>([
            ['counts an extra service row of a gated kind', ON_ALL, { 'slack/match': 1, 'email/extra_in_service': 1 }],
            [
                'does not count an extra service row of another kind',
                { enabled: true, payload: { kinds: ['slack'] } },
                { 'slack/match': 1 },
            ],
        ])('%s', async (_name, shadow, expected) => {
            const records = recordsOf(postgresRecord(7))
            const h = harness(records)
            h.flags.shadow = shadow
            const extra = resolvedFor(postgresRecord(8, 1, 'email'))
            h.resolve.mockResolvedValue({
                ok: true,
                records: { '7': resolvedFor(records['7']), '8': extra },
                missing: [],
                errors: {},
            })

            await h.source.load(['7'])
            await h.source.settled()

            expect(await counts()).toEqual(expected)
        })

        it('counts missing, unreadable and hidden keys per row of one call', async () => {
            const unreadable = postgresRecord(3)
            unreadable.decryptFailures = [{ path: 'access_token', reason: 'undecryptable' }]
            const records = recordsOf(
                postgresRecord(1),
                postgresRecord(2, 1, 'slack', {
                    sensitive_config: { access_token: ACCESS_TOKEN, signing_key: HIDDEN_SECRET },
                }),
                unreadable
            )
            const h = harness(records)
            h.resolve.mockResolvedValue({
                ok: true,
                records: { '2': resolvedFor(postgresRecord(2)) },
                missing: ['1'],
                errors: { '3': { code: 'unreadable_secret' } },
            })

            await h.source.load(['1', '2', '3'])
            await h.source.settled()

            expect(await counts()).toEqual({
                'slack/missing_in_service': 1,
                'slack/hidden_keys': 1,
                'slack/unreadable': 1,
            })
        })
    })

    describe('limits', () => {
        it('admits each row once per 10 minutes', async () => {
            const records = recordsOf(postgresRecord(7))
            const h = harness(records)

            await h.source.load(['7'])
            await h.source.settled()
            jest.advanceTimersByTime(10 * 60_000 - 1)
            await h.source.load(['7'])
            await h.source.settled()

            expect(await counts()).toEqual({ 'slack/match': 1 })

            jest.advanceTimersByTime(1)
            await h.source.load(['7'])
            await h.source.settled()

            expect(await counts()).toEqual({ 'slack/match': 2 })
        })

        it('sends at most 3 resolves in a burst and retries an eligible row after refill', async () => {
            const records = recordsOf(...[1, 2, 3, 4].map((teamId) => postgresRecord(teamId, teamId)))
            const h = harness(records)

            await h.source.load(Object.keys(records))
            await h.source.settled()

            expect(h.resolve).toHaveBeenCalledTimes(3)
            expect(await counts()).toEqual({ 'slack/match': 3 })

            jest.advanceTimersByTime(10_000)
            await h.source.load(['4'])
            await h.source.settled()

            expect(h.resolve.mock.calls.at(-1)).toEqual([4, ['4']])
            expect(await counts()).toEqual({ 'slack/match': 4 })
        })

        it('throttles dual_write_off without cooling down later comparisons', async () => {
            const h = harness(recordsOf(postgresRecord(7)))
            h.flags.dualWrite = undefined

            await h.source.load(['7'])
            await h.source.settled()
            await h.source.load(['7'])
            await h.source.settled()

            expect(await counts()).toEqual({ 'slack/dual_write_off': 1 })

            h.flags.dualWrite = ON_ALL
            jest.advanceTimersByTime(60_000)
            await h.source.load(['7'])
            await h.source.settled()

            expect(await counts()).toEqual({ 'slack/dual_write_off': 1, 'slack/match': 1 })
        })
    })

    it('never puts a secret value, a digest or a token in a log or a metric label', async () => {
        const logSpies = (['debug', 'info', 'warn', 'error'] as const).map((level) =>
            jest.spyOn(logger, level).mockImplementation(() => undefined)
        )
        const records = recordsOf(
            postgresRecord(1, 1, 'slack', {
                sensitive_config: { access_token: ACCESS_TOKEN, signing_key: HIDDEN_SECRET },
            }),
            postgresRecord(2, 2)
        )
        const h = harness(records)
        h.resolve.mockImplementation((teamId: number) =>
            teamId === 1
                ? Promise.resolve({
                      ok: true,
                      records: {
                          '1': { ...resolvedFor(records['1']), credentials: { access_token: SERVICE_TOKEN } },
                      },
                      missing: [],
                      errors: {},
                  })
                : Promise.reject(new Error(ACCESS_TOKEN))
        )

        await h.source.load(['1', '2'])
        await h.source.settled()

        expect(await counts()).toEqual({ 'slack/mismatch': 1, 'slack/error': 1 })
        const logged = JSON.stringify(logSpies.flatMap((spy) => spy.mock.calls))
        expect(logged).toContain('sensitive_config.access_token')
        expect(logged).not.toContain(ACCESS_TOKEN)
        expect(logged).not.toContain(SERVICE_TOKEN)
        expect(logged).not.toContain(HIDDEN_SECRET)
        expect(logged).not.toMatch(/[0-9a-f]{64}/)
        const labels = (await shadowReadTotal.get()).values.map((value) => value.labels)
        for (const label of labels) {
            expect(Object.keys(label).sort()).toEqual(['kind', 'outcome'])
        }
    })
})

describe('ShadowRowLimiter', () => {
    it.each<[string, number, boolean]>([
        ['just inside the interval', 599_999, false],
        ['at the interval', 600_000, true],
    ])('a second admission %s', (_name, elapsed, admitted) => {
        let now = 1_000
        const limiter = new ShadowRowLimiter(() => now)

        expect(limiter.admit('1:7')).toBe(true)
        now += elapsed

        expect(limiter.admit('1:7')).toBe(admitted)
    })

    it('keys rows by team and reference', () => {
        const limiter = new ShadowRowLimiter(() => 0)

        expect([limiter.admit('1:7'), limiter.admit('2:7'), limiter.admit('1:8')]).toEqual([true, true, true])
    })

    it('drops the oldest row when full', () => {
        const limiter = new ShadowRowLimiter(() => 0, 600_000, 2)

        expect([limiter.admit('a'), limiter.admit('b'), limiter.admit('c')]).toEqual([true, true, true])

        expect(limiter.size).toBe(2)
        expect(limiter.admit('a')).toBe(true)
        expect(limiter.admit('c')).toBe(false)
    })
})

describe('ShadowTokenBucket', () => {
    it('gives a burst of 3', () => {
        const bucket = new ShadowTokenBucket(() => 0)

        expect([bucket.take(), bucket.take(), bucket.take(), bucket.take()]).toEqual([true, true, true, false])
    })

    it.each<[string, number, number]>([
        ['no whole token yet', 9_999, 0],
        ['one token after 10 seconds', 10_000, 1],
        ['no more than the burst after a long wait', 3_600_000, 3],
    ])('refills %s', (_name, elapsed, expectedTakes) => {
        let now = 0
        const bucket = new ShadowTokenBucket(() => now)
        while (bucket.take()) {
            continue
        }
        now += elapsed

        let takes = 0
        while (bucket.take()) {
            takes += 1
        }

        expect(takes).toBe(expectedTakes)
    })
})
