import { CredentialsServiceErrorKind, CredentialsServiceResolvedRecord } from './credentials-service-client'
import {
    PostgresShadowRow,
    SHADOW_READ_OUTCOMES,
    canonicalJson,
    compareResolved,
    hasLossyNumber,
    outcomeForErrorKind,
    toShadowReadOutcome,
} from './integration-shadow-compare'

const SALT = Buffer.alloc(32, 7)

function postgresRow(overrides: Partial<PostgresShadowRow> = {}): PostgresShadowRow {
    return {
        reference: '7',
        legacyId: 7,
        teamId: 1,
        kind: 'slack',
        config: { scope: 'chat:write', team: { id: 'T000' } },
        secrets: { access_token: 'xoxb-postgres-token', refresh_token: 'refresh-postgres' },
        unreadable: false,
        ...overrides,
    }
}

function serviceRecord(
    overrides: Partial<CredentialsServiceResolvedRecord['record']> = {},
    credentials: Record<string, unknown> = { access_token: 'xoxb-postgres-token' }
): CredentialsServiceResolvedRecord {
    return {
        record: {
            id: '0f9c4d53-56d5-4c86-9e44-0e4b8a1d5a10',
            legacy_id: 7,
            reference: '7',
            team_id: 1,
            kind: 'slack',
            integration_id: 'T000',
            config: { team: { id: 'T000' }, scope: 'chat:write' },
            errors: '',
            created_at: '2024-01-01T00:00:00.123Z',
            created_by_id: 5,
            auth_type: 'oauth',
            display_name: 'Example workspace',
            is_source_row: false,
            version: 3,
            ...overrides,
        },
        credentials,
        expires_at: null,
    }
}

function okResult(
    records: Record<string, CredentialsServiceResolvedRecord>,
    extra: Partial<{ missing: string[]; errors: Record<string, { code: string }> }> = {}
) {
    return { ok: true as const, records, missing: extra.missing ?? [], errors: extra.errors ?? {} }
}

describe('compareResolved', () => {
    it.each<
        [
            string,
            Partial<PostgresShadowRow>,
            CredentialsServiceResolvedRecord | null,
            Partial<{ missing: string[]; errors: Record<string, { code: string }> }>,
            string,
            string[],
        ]
    >([
        ['equal rows', {}, serviceRecord(), {}, 'match', []],
        [
            'config key order does not matter',
            { config: { team: { id: 'T000' }, scope: 'chat:write' } },
            serviceRecord(),
            {},
            'match',
            [],
        ],
        ['missing ref', {}, null, { missing: ['7'] }, 'missing_in_service', []],
        ['ref in no list', {}, null, {}, 'missing_in_service', []],
        ['service behind', { rowVersion: 4 }, serviceRecord({ source_version: 3 }), {}, 'service_behind', []],
        ['service ahead', { rowVersion: 2 }, serviceRecord({ source_version: 3 }), {}, 'service_ahead', []],
        [
            'a returned forbidden key wins over version skew',
            { rowVersion: 4 },
            serviceRecord({ source_version: 3 }, { access_token: 'xoxb-postgres-token', refresh_token: 'r' }),
            {},
            'mismatch',
            ['sensitive_config.refresh_token'],
        ],
        ['equal versions go on to compare', { rowVersion: 3 }, serviceRecord({ source_version: 3 }), {}, 'match', []],
        [
            'null source version skips the version step',
            { rowVersion: 9 },
            serviceRecord({ source_version: null }),
            {},
            'match',
            [],
        ],
        ['absent source version skips the version step', { rowVersion: 9 }, serviceRecord(), {}, 'match', []],
        ['no row version skips the version step', {}, serviceRecord({ source_version: 1 }), {}, 'match', []],
        [
            'both sides unreadable',
            { unreadable: true },
            null,
            { errors: { '7': { code: 'unreadable_secret' } } },
            'unreadable',
            [],
        ],
        [
            'only the service is unreadable',
            {},
            null,
            { errors: { '7': { code: 'unreadable_secret' } } },
            'mismatch',
            ['unreadable'],
        ],
        ['only Postgres is unreadable', { unreadable: true }, serviceRecord(), {}, 'mismatch', ['unreadable']],
        ['other service error code', {}, null, { errors: { '7': { code: 'unknown' } } }, 'error', []],
        ['team differs', { teamId: 2 }, serviceRecord(), {}, 'mismatch', ['team_id']],
        [
            'a warehouse source row the service does not mark as one',
            { config: { team: { id: 'T000' }, scope: 'chat:write', warehouse_source_type: 'Stripe' } },
            serviceRecord({ config: { team: { id: 'T000' }, scope: 'chat:write', warehouse_source_type: 'Stripe' } }),
            {},
            'mismatch',
            ['is_source_row'],
        ],
        ['kind differs', { kind: 'email' }, serviceRecord({ auth_type: 'credentials' }), {}, 'mismatch', ['kind']],
        ['created_by_id differs', { createdById: 6 }, serviceRecord(), {}, 'mismatch', ['created_by_id']],
        ['display_name differs', { displayName: 'Other' }, serviceRecord(), {}, 'mismatch', ['display_name']],
        ['auth_type differs', { authType: 'api_key' }, serviceRecord(), {}, 'mismatch', ['auth_type']],
        [
            'created_at differs',
            { createdAt: '2024-01-01T00:00:00.124Z' },
            serviceRecord(),
            {},
            'mismatch',
            ['created_at'],
        ],
        [
            'created_at microseconds truncate to ms',
            { createdAt: '2024-01-01T00:00:00.123456+00:00' },
            serviceRecord(),
            {},
            'match',
            [],
        ],
        ['created_at as a Date', { createdAt: new Date('2024-01-01T00:00:00.123Z') }, serviceRecord(), {}, 'match', []],
        [
            'metadata equal when set',
            { createdById: 5, displayName: 'Example workspace', authType: 'oauth' },
            serviceRecord(),
            {},
            'match',
            [],
        ],
        [
            'config value differs',
            { config: { scope: 'chat:read', team: { id: 'T000' } } },
            serviceRecord(),
            {},
            'mismatch',
            ['config.scope'],
        ],
        [
            'config key only in Postgres',
            { config: { scope: 'chat:write', team: { id: 'T000' }, extra: 1 } },
            serviceRecord(),
            {},
            'mismatch',
            ['config.extra'],
        ],
        [
            'config number type differs',
            { config: { scope: 'chat:write', team: { id: 'T000' }, n: 1 } },
            serviceRecord({ config: { scope: 'chat:write', team: { id: 'T000' }, n: '1' } }),
            {},
            'mismatch',
            ['config.n'],
        ],
        [
            'secret value differs',
            {},
            serviceRecord({}, { access_token: 'xoxb-service-token' }),
            {},
            'mismatch',
            ['sensitive_config.access_token'],
        ],
        [
            'secret key only in the service',
            {},
            serviceRecord({}, { access_token: 'xoxb-postgres-token', webhook_secret: 'w' }),
            {},
            'mismatch',
            ['sensitive_config.webhook_secret'],
        ],
        [
            'secret key hidden by the service',
            { secrets: { access_token: 'xoxb-postgres-token', signing_key: 'k' } },
            serviceRecord(),
            {},
            'hidden_keys',
            ['sensitive_config.signing_key'],
        ],
        [
            'oauth client_secret may be hidden',
            { secrets: { access_token: 'xoxb-postgres-token', client_secret: 'c', refresh_token: 'r' } },
            serviceRecord({ auth_type: 'oauth' }),
            {},
            'match',
            [],
        ],
        [
            'non-oauth client_secret must not be hidden',
            { authType: 'token', secrets: { access_token: 'xoxb-postgres-token', client_secret: 'c' } },
            serviceRecord({ auth_type: 'token' }),
            {},
            'hidden_keys',
            ['sensitive_config.client_secret'],
        ],
        [
            'a stored Postgres override determines the auth type',
            { config: { auth_type: 'token' }, secrets: { access_token: 'xoxb-postgres-token', client_secret: 'c' } },
            serviceRecord({ config: { auth_type: 'token' }, auth_type: 'oauth' }),
            {},
            'mismatch',
            ['auth_type'],
        ],
        [
            'the default auth type comes from the Postgres kind',
            { kind: 'firebase', secrets: { access_token: 'xoxb-postgres-token', client_secret: 'c' } },
            serviceRecord({ kind: 'firebase', auth_type: 'oauth' }),
            {},
            'mismatch',
            ['auth_type'],
        ],
        [
            'a kind outside the catalogue leaves the auth type uncompared',
            { kind: 'ably', config: {}, secrets: { access_token: 'xoxb-postgres-token' } },
            serviceRecord({ kind: 'ably', config: {}, auth_type: 'token' }),
            {},
            'match',
            [],
        ],
        [
            'a kind outside the catalogue does not allow the service to omit client_secret',
            { kind: 'example-integration', secrets: { access_token: 'xoxb-postgres-token', client_secret: 'c' } },
            serviceRecord({ kind: 'example-integration', auth_type: 'oauth' }),
            {},
            'hidden_keys',
            ['sensitive_config.client_secret'],
        ],
        [
            'a catalogue credentials kind compares its default auth type',
            { kind: 'databricks', secrets: { access_token: 'xoxb-postgres-token', client_secret: 'c' } },
            serviceRecord({ kind: 'databricks', auth_type: 'oauth' }),
            {},
            'mismatch',
            ['auth_type'],
        ],
        [
            'a catalogue oauth kind outside the CDP kinds may omit client_secret',
            { kind: 'hubspot', secrets: { access_token: 'xoxb-postgres-token', client_secret: 'c' } },
            serviceRecord({ kind: 'hubspot', auth_type: 'oauth' }),
            {},
            'match',
            [],
        ],
        [
            'a non-string stored auth type does not allow the service to omit client_secret',
            {
                config: { auth_type: 5 },
                secrets: { access_token: 'xoxb-postgres-token', client_secret: 'c' },
            },
            serviceRecord({ config: { auth_type: 5 }, auth_type: 'oauth' }),
            {},
            'hidden_keys',
            ['sensitive_config.client_secret'],
        ],
        [
            'non-oauth client_secret returned and equal',
            { authType: 'token', secrets: { access_token: 'xoxb-postgres-token', client_secret: 'c' } },
            serviceRecord({ auth_type: 'token' }, { access_token: 'xoxb-postgres-token', client_secret: 'c' }),
            {},
            'match',
            [],
        ],
        [
            'mismatch wins over hidden keys',
            { secrets: { access_token: 'other', signing_key: 'k' } },
            serviceRecord(),
            {},
            'mismatch',
            ['sensitive_config.access_token'],
        ],
    ])('%s', (_name, rowOverrides, service, lists, outcome, differingFields) => {
        const result = okResult(service ? { '7': service } : {}, lists)

        const [comparison] = compareResolved([postgresRow(rowOverrides)], result, SALT)

        expect(comparison).toEqual({
            reference: '7',
            legacyId: 7,
            kind: rowOverrides.kind ?? 'slack',
            outcome,
            differingFields,
        })
    })

    it.each(['refresh_token', 'client_secret'])('flags a returned OAuth %s even when its value matches', (key) => {
        const secrets = { access_token: 'example-token', [key]: 'example-value' }
        const result = okResult({ '7': serviceRecord({}, secrets) })

        expect(compareResolved([postgresRow({ secrets })], result, SALT)).toEqual([
            {
                reference: '7',
                legacyId: 7,
                kind: 'slack',
                outcome: 'mismatch',
                differingFields: [`sensitive_config.${key}`],
            },
        ])
    })

    it('reports a service record that Postgres did not load as extra_in_service', () => {
        const extra = serviceRecord({ reference: '8', legacy_id: 8, kind: 'email' })

        const comparisons = compareResolved([postgresRow()], okResult({ '7': serviceRecord(), '8': extra }), SALT)

        expect(comparisons).toEqual([
            { reference: '7', legacyId: 7, kind: 'slack', outcome: 'match', differingFields: [] },
            { reference: '8', legacyId: 8, kind: 'email', outcome: 'extra_in_service', differingFields: [] },
        ])
    })

    it('gives error for a row whose value canonical JSON cannot encode', () => {
        const row = postgresRow({ config: { scope: Number.NaN, team: { id: 'T000' } } })

        const [comparison] = compareResolved([row], okResult({ '7': serviceRecord() }), SALT)

        expect(comparison.outcome).toBe('error')
    })

    it('refuses an empty salt', () => {
        expect(() => compareResolved([postgresRow()], okResult({}), Buffer.alloc(0))).toThrow(TypeError)
    })

    it('never puts a value in its result', () => {
        const row = postgresRow({ secrets: { access_token: 'secret-one', signing_key: 'secret-two' } })

        const comparisons = compareResolved(
            [row],
            okResult({ '7': serviceRecord({}, { access_token: 'secret-three' }) }),
            SALT
        )

        expect(JSON.stringify(comparisons)).not.toMatch(/secret-(one|two|three)|chat:write/)
    })
})

describe('outcomeForErrorKind', () => {
    it.each<[CredentialsServiceErrorKind, string]>([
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
    ])('maps %s to %s', (kind, outcome) => {
        expect(outcomeForErrorKind(kind)).toBe(outcome)
    })
})

describe('hasLossyNumber', () => {
    it.each<[string, unknown, boolean]>([
        ['safe integer', { n: Number.MAX_SAFE_INTEGER }, false],
        ['2^53', { n: 2 ** 53 }, true],
        ['negative past the safe range', { n: -(2 ** 53) - 2 }, true],
        ['large float that is not an integer value', { n: 1.5 }, false],
        ['nested in an array', { list: [1, { n: 2 ** 60 }] }, true],
        ['string of digits', { n: '9007199254740993' }, false],
        ['null', null, false],
    ])('%s', (_name, value, expected) => {
        expect(hasLossyNumber(value)).toBe(expected)
    })
})

describe('canonicalJson', () => {
    it.each<[string, unknown, string]>([
        ['sorts keys at every level', { b: 1, a: { d: [1, 'x'], c: null } }, '{"a":{"c":null,"d":[1,"x"]},"b":1}'],
    ])('%s', (_name, value, expected) => {
        expect(canonicalJson(value)).toBe(expected)
    })

    it.each<[string, unknown]>([
        ['infinity', Infinity],
        ['undefined', undefined],
        ['a sparse array', [1, , 3]],
        ['a Date', new Date(0)],
    ])('refuses %s', (_name, value) => {
        expect(() => canonicalJson(value)).toThrow(TypeError)
    })
})

describe('toShadowReadOutcome', () => {
    it.each(SHADOW_READ_OUTCOMES)('keeps %s', (outcome) => {
        expect(toShadowReadOutcome(outcome, true)).toBe(outcome)
    })

    it('throws for an unknown outcome when strict', () => {
        expect(() => toShadowReadOutcome('dropped_queue_full', true)).toThrow('unknown shadow read outcome')
    })

    it('gives error for an unknown outcome when not strict', () => {
        expect(toShadowReadOutcome('dropped_queue_full', false)).toBe('error')
    })
})
