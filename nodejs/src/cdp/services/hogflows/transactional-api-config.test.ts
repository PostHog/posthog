import { TransactionalApiParityConfig, assertTransactionalApiConfig } from './transactional-api-config'

const validProductionConfig = (): TransactionalApiParityConfig => ({
    CLOUD_DEPLOYMENT: 'US',
    CYCLOTRON_NODE_DATABASE_URL: 'postgres://cyclotron:secret@cyclotron-db:5432/cyclotron_node',
    WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET: 'jwt-secret-key',
    ENCRYPTION_SALT_KEYS: 'test-encryption-salt-key-32bytes',
    CDP_SEALED_STATE_KEYS: 'test-sealed-state-key-32bytes-01',
    SES_REGION: 'us-east-1',
    SES_ENDPOINT: '',
    SES_TRACKED_CONFIGURATION_SET: 'posthog-messaging',
    SES_UNTRACKED_CONFIGURATION_SET: 'posthog-messaging-untracked',
    CDP_EMAIL_TRACKING_URL: 'https://t.posthog.com',
    EMAIL_TEAM_SENDING_CAP_MODE: 'off',
    CDP_EMAIL_CALLER_FIELDS_TEAMS: '',
    CDP_EMAIL_UTM_LINK_SCANNER_TEAMS: '',
    CDP_EMAIL_WORKFLOW_RUN_LINK_TAG_TEAMS: '',
    CDP_EMAIL_TEMPLATE_TAGS_TEAMS: '',
    CDP_EMAIL_TEXT_PART_TEAMS: '',
    CDP_EMAIL_SES_ONE_ATTEMPT_TEAMS: '',
    CDP_TRANSACTIONAL_CYCLOTRON_MAX_CONNECTIONS: 10,
    CDP_TRANSACTIONAL_CYCLOTRON_STATEMENT_TIMEOUT_MS: 2000,
    CDP_TRANSACTIONAL_CYCLOTRON_CONNECTION_TIMEOUT_MS: 1000,
    CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS: 25000,
})

describe('assertTransactionalApiConfig', () => {
    it('accepts empty production SES_ENDPOINT, quoted numeric env values, and intentionally empty team lists', () => {
        expect(() =>
            assertTransactionalApiConfig(validProductionConfig(), {
                CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS: '"25000"',
            })
        ).not.toThrow()
    })

    it('accepts explicit SES_ENDPOINT, wildcard and integer team lists, and non-cloud localhost tracking URL', () => {
        expect(() =>
            assertTransactionalApiConfig({
                ...validProductionConfig(),
                CLOUD_DEPLOYMENT: null,
                SES_ENDPOINT: 'http://localhost:4566',
                CDP_EMAIL_TRACKING_URL: 'http://localhost:8010',
                EMAIL_TEAM_SENDING_CAP_MODE: 'enforce',
                CDP_EMAIL_CALLER_FIELDS_TEAMS: '*',
                CDP_EMAIL_UTM_LINK_SCANNER_TEAMS: '1, 2, 42',
                CDP_EMAIL_WORKFLOW_RUN_LINK_TAG_TEAMS: '2',
                CDP_EMAIL_TEMPLATE_TAGS_TEAMS: '*',
                CDP_EMAIL_TEXT_PART_TEAMS: '10,20',
                CDP_EMAIL_SES_ONE_ATTEMPT_TEAMS: '1,2',
            })
        ).not.toThrow()
    })

    it('treats CLOUD_DEPLOYMENT=E2E as non-hosted so local E2E dev defaults pass startup validation', () => {
        expect(() =>
            assertTransactionalApiConfig({
                ...validProductionConfig(),
                CLOUD_DEPLOYMENT: 'E2E',
                WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET: 'local-dev-workflows-transactional-email-jwt',
                ENCRYPTION_SALT_KEYS: '00beef0000beef0000beef0000beef00',
                CDP_SEALED_STATE_KEYS: '00feed0000feed0000feed0000feed00',
                CDP_EMAIL_TRACKING_URL: 'http://localhost:8010',
            })
        ).not.toThrow()
    })

    it.each<[string, Partial<TransactionalApiParityConfig>, string]>([
        [
            'missing CYCLOTRON_NODE_DATABASE_URL',
            { CYCLOTRON_NODE_DATABASE_URL: undefined },
            'CYCLOTRON_NODE_DATABASE_URL',
        ],
        ['blank CYCLOTRON_NODE_DATABASE_URL', { CYCLOTRON_NODE_DATABASE_URL: '   ' }, 'CYCLOTRON_NODE_DATABASE_URL'],
        [
            'missing WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET',
            { WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET: '' },
            'WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET',
        ],
        [
            'comma-only WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET',
            { WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET: ' , ' },
            'WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET',
        ],
        [
            'dev default WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET in hosted cloud',
            {
                CLOUD_DEPLOYMENT: 'US',
                WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET: 'local-dev-workflows-transactional-email-jwt',
            },
            'WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET',
        ],
        [
            'dev default CDP_SEALED_STATE_KEYS in hosted cloud',
            { CLOUD_DEPLOYMENT: 'US', CDP_SEALED_STATE_KEYS: '00feed0000feed0000feed0000feed00' },
            'CDP_SEALED_STATE_KEYS',
        ],
        ['missing ENCRYPTION_SALT_KEYS', { ENCRYPTION_SALT_KEYS: ' , ' }, 'ENCRYPTION_SALT_KEYS'],
        [
            'truncated secondary key in ENCRYPTION_SALT_KEYS',
            { ENCRYPTION_SALT_KEYS: 'test-encryption-salt-key-32bytes,too-short' },
            'ENCRYPTION_SALT_KEYS',
        ],
        ['missing CDP_SEALED_STATE_KEYS', { CDP_SEALED_STATE_KEYS: '' }, 'CDP_SEALED_STATE_KEYS'],
        ['comma-only CDP_SEALED_STATE_KEYS', { CDP_SEALED_STATE_KEYS: ' , ' }, 'CDP_SEALED_STATE_KEYS'],
        ['short malformed CDP_SEALED_STATE_KEYS', { CDP_SEALED_STATE_KEYS: 'too-short' }, 'CDP_SEALED_STATE_KEYS'],
        ['missing SES_REGION', { SES_REGION: '' }, 'SES_REGION'],
        ['scheme-less SES_ENDPOINT', { SES_ENDPOINT: 'localhost:4566' }, 'SES_ENDPOINT'],
        ['non-HTTP SES_ENDPOINT', { SES_ENDPOINT: 'ftp://ses.internal' }, 'SES_ENDPOINT'],
        [
            'missing SES_TRACKED_CONFIGURATION_SET',
            { SES_TRACKED_CONFIGURATION_SET: '' },
            'SES_TRACKED_CONFIGURATION_SET',
        ],
        [
            'missing SES_UNTRACKED_CONFIGURATION_SET',
            { SES_UNTRACKED_CONFIGURATION_SET: '' },
            'SES_UNTRACKED_CONFIGURATION_SET',
        ],
        ['missing CDP_EMAIL_TRACKING_URL', { CDP_EMAIL_TRACKING_URL: '' }, 'CDP_EMAIL_TRACKING_URL'],
        ['malformed CDP_EMAIL_TRACKING_URL', { CDP_EMAIL_TRACKING_URL: 'not-a-url' }, 'CDP_EMAIL_TRACKING_URL'],
        [
            'localhost CDP_EMAIL_TRACKING_URL in hosted cloud',
            { CLOUD_DEPLOYMENT: 'US', CDP_EMAIL_TRACKING_URL: 'http://localhost:8010' },
            'CDP_EMAIL_TRACKING_URL',
        ],
        [
            'loopback IP CDP_EMAIL_TRACKING_URL in hosted cloud',
            { CLOUD_DEPLOYMENT: 'EU', CDP_EMAIL_TRACKING_URL: 'http://127.0.0.1:8010' },
            'CDP_EMAIL_TRACKING_URL',
        ],
        [
            'invalid EMAIL_TEAM_SENDING_CAP_MODE',
            { EMAIL_TEAM_SENDING_CAP_MODE: 'enforced' },
            'EMAIL_TEAM_SENDING_CAP_MODE',
        ],
        [
            'non-numeric CDP_EMAIL_CALLER_FIELDS_TEAMS',
            { CDP_EMAIL_CALLER_FIELDS_TEAMS: '1,abc' },
            'CDP_EMAIL_CALLER_FIELDS_TEAMS',
        ],
        [
            'padded wildcard CDP_EMAIL_CALLER_FIELDS_TEAMS',
            { CDP_EMAIL_CALLER_FIELDS_TEAMS: ' * ' },
            'CDP_EMAIL_CALLER_FIELDS_TEAMS',
        ],
        [
            'trailing comma CDP_EMAIL_UTM_LINK_SCANNER_TEAMS',
            { CDP_EMAIL_UTM_LINK_SCANNER_TEAMS: '2,' },
            'CDP_EMAIL_UTM_LINK_SCANNER_TEAMS',
        ],
        [
            'zero team id in CDP_EMAIL_WORKFLOW_RUN_LINK_TAG_TEAMS',
            { CDP_EMAIL_WORKFLOW_RUN_LINK_TAG_TEAMS: '0' },
            'CDP_EMAIL_WORKFLOW_RUN_LINK_TAG_TEAMS',
        ],
        [
            'negative team id in CDP_EMAIL_TEMPLATE_TAGS_TEAMS',
            { CDP_EMAIL_TEMPLATE_TAGS_TEAMS: '-1' },
            'CDP_EMAIL_TEMPLATE_TAGS_TEAMS',
        ],
        [
            'mixed wildcard in CDP_EMAIL_TEXT_PART_TEAMS',
            { CDP_EMAIL_TEXT_PART_TEAMS: '*,2' },
            'CDP_EMAIL_TEXT_PART_TEAMS',
        ],
        [
            'invalid CDP_EMAIL_SES_ONE_ATTEMPT_TEAMS',
            { CDP_EMAIL_SES_ONE_ATTEMPT_TEAMS: 'all' },
            'CDP_EMAIL_SES_ONE_ATTEMPT_TEAMS',
        ],
        [
            'zero CDP_TRANSACTIONAL_CYCLOTRON_MAX_CONNECTIONS',
            { CDP_TRANSACTIONAL_CYCLOTRON_MAX_CONNECTIONS: 0 },
            'CDP_TRANSACTIONAL_CYCLOTRON_MAX_CONNECTIONS',
        ],
        [
            'zero CDP_TRANSACTIONAL_CYCLOTRON_STATEMENT_TIMEOUT_MS',
            { CDP_TRANSACTIONAL_CYCLOTRON_STATEMENT_TIMEOUT_MS: 0 },
            'CDP_TRANSACTIONAL_CYCLOTRON_STATEMENT_TIMEOUT_MS',
        ],
        [
            'NaN CDP_TRANSACTIONAL_CYCLOTRON_CONNECTION_TIMEOUT_MS',
            { CDP_TRANSACTIONAL_CYCLOTRON_CONNECTION_TIMEOUT_MS: Number.NaN },
            'CDP_TRANSACTIONAL_CYCLOTRON_CONNECTION_TIMEOUT_MS',
        ],
        [
            'over-limit CDP_TRANSACTIONAL_CYCLOTRON_MAX_CONNECTIONS',
            { CDP_TRANSACTIONAL_CYCLOTRON_MAX_CONNECTIONS: 1_001 },
            'CDP_TRANSACTIONAL_CYCLOTRON_MAX_CONNECTIONS',
        ],
        [
            'over-int32 CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS',
            { CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS: 2_147_483_648 },
            'CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS',
        ],
        [
            'negative CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS',
            { CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS: -5 },
            'CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS',
        ],
    ])('rejects %s', (_desc, overrides, expectedKey) => {
        expect(() => assertTransactionalApiConfig({ ...validProductionConfig(), ...overrides }, {})).toThrow(
            expectedKey
        )
    })

    it.each<[string, NodeJS.ProcessEnv, string]>([
        [
            'unit suffix in drain timeout env',
            { CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS: '25s' },
            'CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS',
        ],
        [
            'underscore separator in drain timeout env',
            { CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS: '25_000' },
            'CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS',
        ],
        [
            'non-numeric connection timeout env',
            { CDP_TRANSACTIONAL_CYCLOTRON_CONNECTION_TIMEOUT_MS: 'bogus' },
            'CDP_TRANSACTIONAL_CYCLOTRON_CONNECTION_TIMEOUT_MS',
        ],
        [
            'empty statement timeout env',
            { CDP_TRANSACTIONAL_CYCLOTRON_STATEMENT_TIMEOUT_MS: '' },
            'CDP_TRANSACTIONAL_CYCLOTRON_STATEMENT_TIMEOUT_MS',
        ],
        [
            'over-int32 drain timeout env',
            { CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS: '2147483648' },
            'CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS',
        ],
    ])('rejects raw env %s even when parsed config holds a coerced number', (_desc, env, expectedKey) => {
        expect(() => assertTransactionalApiConfig(validProductionConfig(), env)).toThrow(expectedKey)
    })

    it('reports all configuration errors together on startup failure', () => {
        let message = ''
        try {
            assertTransactionalApiConfig({
                ...validProductionConfig(),
                CDP_SEALED_STATE_KEYS: '',
                SES_REGION: '',
                CDP_EMAIL_CALLER_FIELDS_TEAMS: 'bad',
            })
        } catch (error) {
            message = error instanceof Error ? error.message : String(error)
        }

        expect(message).toContain('CDP_SEALED_STATE_KEYS')
        expect(message).toContain('SES_REGION')
        expect(message).toContain('CDP_EMAIL_CALLER_FIELDS_TEAMS')
    })
})
