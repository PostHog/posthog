import { mockInternalFetch } from '~/tests/helpers/mocks/request.mock'

import { generateKeyPairSync } from 'node:crypto'
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import { getDefaultConfig, overrideWithEnv } from '~/common/config/config'
import { parseJSON } from '~/common/utils/json-parse'
import { Team } from '~/types'

import { EncryptedFields } from '../../utils/encryption-utils'
import { IntegrationSourceConfig, createIntegrationSource, shadowTeamLookup } from './create-integration-source'
import { PostgresIntegrationSource } from './postgres-integration-source'
import { ShadowIntegrationSource } from './shadow-integration-source'

const mockIsProdEnv = jest.fn<boolean, []>()
jest.mock('~/common/utils/env-utils', () => ({
    ...jest.requireActual('~/common/utils/env-utils'),
    isProdEnv: () => mockIsProdEnv(),
}))

const mockEvaluateFeatureFlags = jest.fn()
jest.mock('~/common/utils/posthog', () => ({
    ...jest.requireActual('~/common/utils/posthog'),
    evaluateFeatureFlags: (...args: unknown[]) => mockEvaluateFeatureFlags(...args),
}))

const KEY_PATH = '/keys/integrations-signing.pem'

function buildConfig(overrides: Partial<IntegrationSourceConfig> = {}): IntegrationSourceConfig {
    return {
        CLOUD_DEPLOYMENT: 'US',
        CREDENTIALS_SERVICE_URL: 'https://credentials-service.example.com',
        CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH: KEY_PATH,
        ...overrides,
    }
}

function buildTeam(overrides: Partial<Team> = {}): Team {
    return {
        id: 7,
        uuid: '0194b6a0-0000-7000-8000-000000000007',
        organization_id: '0194b6a0-0000-7000-8000-0000000000aa',
        ...overrides,
    } as Team
}

describe('createIntegrationSource', () => {
    const query = jest.fn()
    const getTeam = jest.fn()
    const postgres = { query } as any
    const encryptedFields = new EncryptedFields('00beef0000beef0000beef0000beef00')

    function build(config: IntegrationSourceConfig) {
        return createIntegrationSource({ postgres, encryptedFields, teamManager: { getTeam }, config })
    }

    beforeEach(() => {
        jest.clearAllMocks()
        mockIsProdEnv.mockReturnValue(true)
        mockEvaluateFeatureFlags.mockResolvedValue({})
        query.mockResolvedValue({ rows: [] })
        getTeam.mockResolvedValue(buildTeam())
    })

    it.each([
        ['no url', { CREDENTIALS_SERVICE_URL: '' }],
        ['no key path', { CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH: '' }],
        ['neither value', { CREDENTIALS_SERVICE_URL: '', CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH: '' }],
        ['plain http to an outside host in production', { CREDENTIALS_SERVICE_URL: 'http://example.com' }],
        [
            'plain http to a host that only starts like a cluster host',
            { CREDENTIALS_SERVICE_URL: 'http://credentials.svc.cluster.local.example.com' },
        ],
        ['a value that is not a url', { CREDENTIALS_SERVICE_URL: 'credentials-service' }],
    ])('returns the postgres source and makes no call for %s', async (_label, overrides) => {
        const source = build(buildConfig(overrides))
        query.mockResolvedValue({ rows: [{ id: 1, team_id: 7, kind: 'slack', config: {}, sensitive_config: {} }] })

        expect(source).toBeInstanceOf(PostgresIntegrationSource)
        expect(source.name).toBe('postgres')

        const records = await source.load(['1'])

        expect(Object.keys(records)).toEqual(['1'])
        expect(getTeam).not.toHaveBeenCalled()
        expect(mockEvaluateFeatureFlags).not.toHaveBeenCalled()
        expect(mockInternalFetch).not.toHaveBeenCalled()
    })

    it.each([
        ['an https url', 'https://credentials-service.example.com'],
        ['a cluster-local http url', 'http://credentials.posthog.svc.cluster.local:8080'],
    ])('returns the shadow source around the postgres source for %s in production', (_label, url) => {
        const source = build(buildConfig({ CREDENTIALS_SERVICE_URL: url }))

        expect(source).toBeInstanceOf(ShadowIntegrationSource)
        expect(source.name).toBe('postgres')
        expect(mockEvaluateFeatureFlags).not.toHaveBeenCalled()
        expect(mockInternalFetch).not.toHaveBeenCalled()
    })

    it('loads from postgres, and the shadow reads the team and the flags with the region', async () => {
        const source = build(buildConfig()) as ShadowIntegrationSource
        query.mockResolvedValue({ rows: [{ id: 1, team_id: 7, kind: 'slack', config: {}, sensitive_config: {} }] })

        const records = await source.load(['1'])
        await source.settled()

        expect(Object.keys(records)).toEqual(['1'])
        expect(query).toHaveBeenCalledTimes(1)
        expect(getTeam).toHaveBeenCalledWith(7)
        expect(mockEvaluateFeatureFlags).toHaveBeenCalledTimes(1)
        const [distinctId, flagKeys, options] = mockEvaluateFeatureFlags.mock.calls[0]
        expect(distinctId).toBe(buildTeam().uuid)
        expect(flagKeys).toEqual(['integrations-service-shadow-read', 'integrations-service-dual-write'])
        expect(options.personProperties).toEqual({ team_id: '7', region: 'US' })
        expect(options.groups.organization).toBe(buildTeam().organization_id)
    })

    it.each([
        ['US', { team_id: '7', region: 'US' }],
        ['EU', { team_id: '7', region: 'EU' }],
        [null, { team_id: '7' }],
    ])('sends the person properties for CLOUD_DEPLOYMENT %s', async (cloudDeployment, personProperties) => {
        const source = build(buildConfig({ CLOUD_DEPLOYMENT: cloudDeployment })) as ShadowIntegrationSource
        query.mockResolvedValue({ rows: [{ id: 1, team_id: 7, kind: 'slack', config: {}, sensitive_config: {} }] })

        await source.load(['1'])
        await source.settled()

        expect(mockEvaluateFeatureFlags.mock.calls[0][2].personProperties).toEqual(personProperties)
    })

    it('sends a signed resolve request when both flags are enabled', async () => {
        const keyDir = mkdtempSync(join(tmpdir(), 'integration-source-'))
        try {
            const { privateKey } = generateKeyPairSync('ed25519')
            const keyPath = join(keyDir, 'signing.pem')
            writeFileSync(keyPath, privateKey.export({ type: 'pkcs8', format: 'pem' }))
            const source = build(
                buildConfig({ CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH: keyPath })
            ) as ShadowIntegrationSource
            query.mockResolvedValue({ rows: [{ id: 1, team_id: 7, kind: 'slack', config: {}, sensitive_config: {} }] })
            const on = { enabled: true, payload: { kinds: ['*'] } }
            mockEvaluateFeatureFlags.mockResolvedValue({
                'integrations-service-shadow-read': on,
                'integrations-service-dual-write': on,
            })
            const body = JSON.stringify({ records: {}, missing: ['1'], errors: {} })
            mockInternalFetch.mockResolvedValue({
                status: 200,
                headers: {},
                text: () => Promise.resolve(body),
                json: () => Promise.resolve(parseJSON(body)),
                dump: () => Promise.resolve(),
            })

            expect(Object.keys(await source.load(['1']))).toEqual(['1'])
            await source.settled()
            const [url, options] = mockInternalFetch.mock.calls[0]
            expect(url).toBe('https://credentials-service.example.com/v1/integrations/resolve')
            expect(parseJSON(options!.body as string)).toEqual({ refs: ['1'] })
            const token = (options!.headers as Record<string, string>).Authorization.split(' ')[1]
            expect(parseJSON(Buffer.from(token.split('.')[1], 'base64url').toString())).toMatchObject({
                owner: { type: 'team', id: 7 },
                refs: ['1'],
                ops: ['resolve'],
            })
        } finally {
            rmSync(keyDir, { recursive: true, force: true })
        }
    })

    it('keeps the postgres source when the config loader leaves both values unset', () => {
        const config = overrideWithEnv(getDefaultConfig(), {})

        expect(config.CREDENTIALS_SERVICE_URL).toBe('')
        expect(config.CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH).toBe('')
        expect(build(config)).toBeInstanceOf(PostgresIntegrationSource)
    })
})

describe('shadowTeamLookup', () => {
    it('maps the team to the shadow identity', async () => {
        const lookup = shadowTeamLookup({ getTeam: jest.fn().mockResolvedValue(buildTeam()) })

        await expect(lookup(7)).resolves.toEqual({
            id: 7,
            uuid: '0194b6a0-0000-7000-8000-000000000007',
            organizationId: '0194b6a0-0000-7000-8000-0000000000aa',
        })
    })

    it('gives null for a missing team', async () => {
        const getTeam = jest.fn().mockResolvedValue(null)

        await expect(shadowTeamLookup({ getTeam })(99)).resolves.toBeNull()
        expect(getTeam).toHaveBeenCalledWith(99)
    })

    it('passes a lookup failure on to the caller', async () => {
        const lookup = shadowTeamLookup({ getTeam: jest.fn().mockRejectedValue(new Error('db down')) })

        await expect(lookup(7)).rejects.toThrow('db down')
    })
})

describe('integration source construction sites', () => {
    const SRC = join(__dirname, '../../..')

    it.each([
        'server.ts',
        'servers/error-tracking-server.ts',
        'servers/analytics-ingestion.ts',
        'servers/ingestion-general-server.ts',
        'common/utils/db/hub.ts',
    ])('%s builds the source with the factory', (file) => {
        const text = readFileSync(join(SRC, file), 'utf8')

        expect(text).toContain('createIntegrationSource(')
        expect(text).not.toContain('new PostgresIntegrationSource(')
    })
})
