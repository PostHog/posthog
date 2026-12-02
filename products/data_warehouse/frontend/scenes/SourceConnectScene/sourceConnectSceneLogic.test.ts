import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { lemonToast } from 'lib/lemon-ui/LemonToast'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { SourceConfigResponseApi } from 'products/warehouse_sources/frontend/generated/api.schemas'

import { availableSourcesLogic } from '../NewSourceScene/availableSourcesLogic'
import { sourceConnectSceneLogic } from './sourceConnectSceneLogic'

const AVAILABLE_SOURCES: Record<string, SourceConfigResponseApi> = {
    Postgres: {
        name: 'Postgres',
        iconPath: '',
        caption: '',
        fields: [{ type: 'text', name: 'host', label: 'Host', required: true, placeholder: '' }],
    } as unknown as SourceConfigResponseApi,
    Hubspot: {
        name: 'Hubspot',
        iconPath: '',
        caption: '',
        fields: [
            {
                type: 'oauth',
                name: 'hubspot_integration_id',
                label: 'Hubspot account',
                required: true,
                kind: 'hubspot',
            },
        ],
    } as unknown as SourceConfigResponseApi,
    Stripe: {
        name: 'Stripe',
        iconPath: '',
        caption: '',
        fields: [
            {
                type: 'select',
                name: 'auth_method',
                label: 'Auth method',
                required: true,
                defaultValue: 'api_key',
                options: [
                    {
                        label: 'API key',
                        value: 'api_key',
                        fields: [
                            {
                                type: 'password',
                                name: 'stripe_secret_key',
                                label: 'Secret key',
                                required: true,
                                placeholder: '',
                            },
                        ],
                    },
                    {
                        label: 'OAuth',
                        value: 'oauth',
                        fields: [
                            {
                                type: 'oauth',
                                name: 'stripe_integration_id',
                                label: 'Stripe account',
                                required: true,
                                kind: 'stripe',
                            },
                        ],
                    },
                ],
            },
        ],
    } as unknown as SourceConfigResponseApi,
    MySQL: {
        name: 'MySQL',
        iconPath: '',
        caption: '',
        fields: [
            { type: 'text', name: 'host', label: 'Host', required: true, placeholder: '' },
            { type: 'ssh-tunnel', name: 'ssh_tunnel', label: 'Use SSH tunnel?' },
        ],
    } as unknown as SourceConfigResponseApi,
    Slack: {
        name: 'Slack',
        iconPath: '',
        caption: '',
        fields: [
            { type: 'text', name: 'start_date', label: 'Start date', required: false, placeholder: '' },
            { type: 'switch-group', name: 'join_public_channels', label: 'Join channels', default: true, fields: [] },
            {
                type: 'select',
                name: 'channel_types',
                label: 'Channel types',
                required: false,
                multiple: true,
                defaultValue: 'public',
                options: [{ label: 'Public', value: 'public' }],
            },
        ],
    } as unknown as SourceConfigResponseApi,
}

const MIGRATION_ID = '01a1a3b0-0000-7000-8000-000000000001'
const ITEM_ID = '01a1a3b0-0000-7000-8000-000000000002'
const OTHER_ITEM_ID = '01a1a3b0-0000-7000-8000-000000000003'
const ITEM = {
    id: ITEM_ID,
    proposal: { prefill: { host: 'db.example.com', ssh_tunnel: { host: 'bastion.example.com' } } },
}

describe('sourceConnectSceneLogic', () => {
    let unmountAvailableSources: () => void
    let unmountLogic: () => void

    beforeEach(() => {
        useMocks({
            get: {
                '/api/environments/:team_id/external_data_sources/wizard/': AVAILABLE_SOURCES,
                '/api/projects/:team_id/warehouse_migrations/:id/items/:item_id/': ITEM,
            },
            post: {
                '/api/projects/:team_id/external_data_sources/store_credentials/': () => [
                    400,
                    { message: 'Could not connect to the database. Check the host, then try again.' },
                ],
            },
        })
        initKeaTests()
        unmountAvailableSources = availableSourcesLogic.mount()
        availableSourcesLogic.actions.loadSuccess(AVAILABLE_SOURCES)
        unmountLogic = sourceConnectSceneLogic.mount()
    })

    afterEach(() => {
        unmountLogic()
        unmountAvailableSources()
    })

    // Links from before the form moved under the index carry `?kind=`, and agents hand them out for a day.
    it.each([
        ['/data-warehouse/connect/Postgres', 'Postgres', 'Postgres'],
        ['/data-warehouse/connect/HUBSPOT', 'HUBSPOT', 'Hubspot'],
        ['/data-warehouse/connect?kind=postgres&utm_source=wizard', 'postgres', 'Postgres'],
    ])('opens %s on the form of source config %s', (url, kind, expectedName) => {
        router.actions.push(url)

        expect(router.values.location.pathname).toMatch(new RegExp(`/data-warehouse/connect/${kind}$`))
        expect(sourceConnectSceneLogic.values.kind).toEqual(kind)
        expect(sourceConnectSceneLogic.values.sourceConfig?.name).toEqual(expectedName)
    })

    it.each([
        ['creates the source and returns to the index', 201, /\/data-warehouse\/connect$/],
        ['stays on the form when PostHog cannot create the source', 400, /\/data-warehouse\/connect\/Postgres$/],
    ])('opened from the index, %s', async (_name, setupStatus, expectedPath) => {
        const setupBodies: unknown[] = []
        useMocks({
            post: {
                '/api/projects/:team_id/external_data_sources/store_credentials/': () => [
                    201,
                    {
                        credential_id: 'ba07775f-8eaf-4d09-aa6f-50e37f17f243',
                        source_type: 'Postgres',
                        created_at: '2026-06-10T00:00:00Z',
                        expires_at: '2026-06-11T00:00:00Z',
                    },
                ],
                '/api/projects/:team_id/external_data_sources/setup/': async ({ request }) => {
                    setupBodies.push(await request.json())
                    return setupStatus === 201
                        ? [201, { id: 'new-source' }]
                        : [400, { message: 'Could not reach the database.', code: 'credential_validation_failed' }]
                },
            },
        })
        router.actions.push('/data-warehouse/connect/Postgres?return_to=index')
        sourceConnectSceneLogic.actions.setCredentialsFormValue('payload', { host: 'db.example.com' })

        await expectLogic(sourceConnectSceneLogic, () => {
            sourceConnectSceneLogic.actions.submitCredentialsForm()
        }).toFinishAllListeners()

        expect(setupBodies).toEqual([
            {
                source_type: 'Postgres',
                payload: { credential_id: 'ba07775f-8eaf-4d09-aa6f-50e37f17f243' },
                created_via: 'web',
            },
        ])
        expect(router.values.location.pathname).toMatch(expectedPath)
        expect(router.values.searchParams).not.toHaveProperty('credential_id')
    })

    it('opens the next source from the index without the values typed into the last one', () => {
        router.actions.push('/data-warehouse/connect/Postgres?return_to=index')
        sourceConnectSceneLogic.actions.setCredentialsFormValue('payload', { host: 'db.example.com' })

        router.actions.push('/data-warehouse/connect')
        router.actions.push('/data-warehouse/connect/MySQL?return_to=index')

        expect(sourceConnectSceneLogic.values.credentialsForm.payload).toEqual({})
    })

    it('drops the result of a submit once the person has opened another source', async () => {
        const errorToast = jest.spyOn(lemonToast, 'error').mockReturnValue(undefined as any)
        let release: () => void = () => {}
        const stored = new Promise<void>((resolve) => {
            release = resolve
        })
        const setupBodies: unknown[] = []
        useMocks({
            post: {
                '/api/projects/:team_id/external_data_sources/store_credentials/': async () => {
                    await stored
                    return [
                        201,
                        {
                            credential_id: 'ba07775f-8eaf-4d09-aa6f-50e37f17f243',
                            source_type: 'Postgres',
                            created_at: '2026-06-10T00:00:00Z',
                            expires_at: '2026-06-11T00:00:00Z',
                        },
                    ]
                },
                '/api/projects/:team_id/external_data_sources/setup/': async ({ request }) => {
                    setupBodies.push(await request.json())
                    return [201, { id: 'new-source' }]
                },
            },
        })
        router.actions.push('/data-warehouse/connect/Postgres?return_to=index')
        sourceConnectSceneLogic.actions.setCredentialsFormValue('payload', { host: 'db.example.com' })

        sourceConnectSceneLogic.actions.submitCredentialsForm()
        router.actions.push('/data-warehouse/connect')
        router.actions.push('/data-warehouse/connect/MySQL?return_to=index')
        release()
        await expectLogic(sourceConnectSceneLogic).toFinishAllListeners()

        expect(setupBodies).toEqual([])
        expect(errorToast).not.toHaveBeenCalled()
        expect(router.values.location.pathname).toMatch(/\/data-warehouse\/connect\/MySQL$/)
        errorToast.mockRestore()
    })

    it.each([
        ['Hubspot', 'oauth'],
        ['Postgres', 'credentials'],
        ['Stripe', 'both'],
    ])('tells the person how to connect %s: %s', (kind, expected) => {
        router.actions.push(`/data-warehouse/connect/${kind}`)

        expect(sourceConnectSceneLogic.values.sourceConnectMethod).toEqual(expected)
    })

    it('returns no source config for an unknown or missing kind', () => {
        router.actions.push('/data-warehouse/connect?kind=NotARealSource')
        expect(sourceConnectSceneLogic.values.sourceConfig).toBeNull()

        router.actions.push('/data-warehouse/connect')
        expect(sourceConnectSceneLogic.values.kind).toBeNull()
        expect(sourceConnectSceneLogic.values.sourceConfig).toBeNull()
    })

    it('starts with no stored credential and records one after setStoredCredential', () => {
        expect(sourceConnectSceneLogic.values.storedCredential).toBeNull()
        sourceConnectSceneLogic.actions.setStoredCredential({
            credential_id: 'ba07775f-8eaf-4d09-aa6f-50e37f17f243',
            source_type: 'Postgres',
            created_at: '2026-06-10T00:00:00Z',
            expires_at: '2026-06-11T00:00:00Z',
        })
        expect(sourceConnectSceneLogic.values.storedCredential?.credential_id).toEqual(
            'ba07775f-8eaf-4d09-aa6f-50e37f17f243'
        )
    })

    it('prefills a migration item once, without overwriting what the user typed', async () => {
        const url = `/data-warehouse/connect?kind=Postgres&migration_id=${MIGRATION_ID}&migration_item_id=${ITEM_ID}`
        await expectLogic(sourceConnectSceneLogic, () => router.actions.push(url)).toFinishAllListeners()
        expect(sourceConnectSceneLogic.values.migrationPrefillLoading).toBe(false)
        expect(sourceConnectSceneLogic.values.credentialsForm.payload).toEqual({
            host: 'db.example.com',
            ssh_tunnel: { host: 'bastion.example.com' },
        })

        sourceConnectSceneLogic.actions.setCredentialsFormValue(['payload', 'host'], 'typed.example.com')
        await expectLogic(sourceConnectSceneLogic, () =>
            sourceConnectSceneLogic.actions.loadMigrationPrefill(MIGRATION_ID, ITEM_ID)
        ).toFinishAllListeners()
        expect(sourceConnectSceneLogic.values.credentialsForm.payload.host).toEqual('typed.example.com')
    })

    it('ignores migration params that are not ids', async () => {
        const url = `/data-warehouse/connect?kind=Postgres&migration_id=../../other%3F&migration_item_id=${ITEM_ID}`
        await expectLogic(sourceConnectSceneLogic, () => router.actions.push(url))
            .toNotHaveDispatchedActions(['loadMigrationPrefill'])
            .toFinishAllListeners()
        expect(sourceConnectSceneLogic.values.credentialsForm.payload).toEqual({})
    })

    it('loads the prefill again after a failed request', async () => {
        const errorToast = jest.spyOn(lemonToast, 'error').mockReturnValue(undefined as any)
        useMocks({ get: { '/api/projects/:team_id/warehouse_migrations/:id/items/:item_id/': () => [500, {}] } })
        await expectLogic(sourceConnectSceneLogic, () =>
            sourceConnectSceneLogic.actions.loadMigrationPrefill(MIGRATION_ID, ITEM_ID)
        ).toFinishAllListeners()
        expect(errorToast).toHaveBeenCalled()
        expect(sourceConnectSceneLogic.values.migrationPrefillLoading).toBe(false)
        expect(sourceConnectSceneLogic.values.loadedMigrationItemId).toBeNull()

        useMocks({ get: { '/api/projects/:team_id/warehouse_migrations/:id/items/:item_id/': ITEM } })
        await expectLogic(sourceConnectSceneLogic, () =>
            sourceConnectSceneLogic.actions.loadMigrationPrefill(MIGRATION_ID, ITEM_ID)
        ).toFinishAllListeners()
        expect(sourceConnectSceneLogic.values.credentialsForm.payload.host).toEqual('db.example.com')
        errorToast.mockRestore()
    })

    it.each([
        ['another item', true],
        ['the plain connect page', false],
    ])('drops values typed for %s when a migration item opens', async (_name, fromItem) => {
        if (fromItem) {
            await expectLogic(sourceConnectSceneLogic, () =>
                sourceConnectSceneLogic.actions.loadMigrationPrefill(MIGRATION_ID, ITEM_ID)
            ).toFinishAllListeners()
        }
        sourceConnectSceneLogic.actions.setCredentialsFormValue(['payload', 'password'], 'typed-elsewhere')
        sourceConnectSceneLogic.actions.setStoredCredential({
            credential_id: 'ba07775f-8eaf-4d09-aa6f-50e37f17f243',
            source_type: 'Postgres',
            created_at: '2026-06-10T00:00:00Z',
            expires_at: '2026-06-11T00:00:00Z',
        })
        useMocks({
            get: {
                '/api/projects/:team_id/warehouse_migrations/:id/items/:item_id/': {
                    id: OTHER_ITEM_ID,
                    proposal: { prefill: { host: 'other.example.com' } },
                },
            },
        })

        await expectLogic(sourceConnectSceneLogic, () =>
            sourceConnectSceneLogic.actions.loadMigrationPrefill(MIGRATION_ID, OTHER_ITEM_ID)
        ).toFinishAllListeners()

        expect(sourceConnectSceneLogic.values.credentialsForm.payload).toEqual({ host: 'other.example.com' })
        expect(sourceConnectSceneLogic.values.storedCredential).toBeNull()
    })

    it('reloads an item after another item failed in between', async () => {
        jest.spyOn(lemonToast, 'error').mockReturnValue(undefined as any)
        await expectLogic(sourceConnectSceneLogic, () =>
            sourceConnectSceneLogic.actions.loadMigrationPrefill(MIGRATION_ID, ITEM_ID)
        ).toFinishAllListeners()
        useMocks({ get: { '/api/projects/:team_id/warehouse_migrations/:id/items/:item_id/': () => [500, {}] } })
        await expectLogic(sourceConnectSceneLogic, () =>
            sourceConnectSceneLogic.actions.loadMigrationPrefill(MIGRATION_ID, OTHER_ITEM_ID)
        ).toFinishAllListeners()

        useMocks({ get: { '/api/projects/:team_id/warehouse_migrations/:id/items/:item_id/': ITEM } })
        await expectLogic(sourceConnectSceneLogic, () =>
            sourceConnectSceneLogic.actions.loadMigrationPrefill(MIGRATION_ID, ITEM_ID)
        ).toFinishAllListeners()

        expect(sourceConnectSceneLogic.values.credentialsForm.payload.host).toEqual('db.example.com')
        jest.restoreAllMocks()
    })

    it('drops a pending prefill when the migration link is removed', async () => {
        let release: () => void = () => {}
        const released = new Promise<void>((resolve) => {
            release = resolve
        })
        useMocks({
            get: {
                '/api/projects/:team_id/warehouse_migrations/:id/items/:item_id/': async () => {
                    await released
                    return [200, ITEM]
                },
            },
        })
        router.actions.push(
            `/data-warehouse/connect?kind=Postgres&migration_id=${MIGRATION_ID}&migration_item_id=${ITEM_ID}`
        )
        router.actions.push('/data-warehouse/connect?kind=Postgres')
        release()
        await expectLogic(sourceConnectSceneLogic).toFinishAllListeners()

        expect(sourceConnectSceneLogic.values.credentialsForm.payload).toEqual({})
        expect(sourceConnectSceneLogic.values.migrationPrefillLoading).toBe(false)
    })

    it('keeps the prefill of the latest item when an earlier request finishes last', async () => {
        let releaseFirst: () => void = () => {}
        const firstReleased = new Promise<void>((resolve) => {
            releaseFirst = resolve
        })
        useMocks({
            get: {
                '/api/projects/:team_id/warehouse_migrations/:id/items/:item_id/': async (req) => {
                    if (req.params.item_id === ITEM_ID) {
                        await firstReleased
                        return [200, ITEM]
                    }
                    return [200, { id: OTHER_ITEM_ID, proposal: { prefill: { host: 'other.example.com' } } }]
                },
            },
        })
        sourceConnectSceneLogic.actions.loadMigrationPrefill(MIGRATION_ID, ITEM_ID)
        await expectLogic(sourceConnectSceneLogic, () =>
            sourceConnectSceneLogic.actions.loadMigrationPrefill(MIGRATION_ID, OTHER_ITEM_ID)
        ).toDispatchActions(['migrationPrefillLoaded'])
        releaseFirst()
        await expectLogic(sourceConnectSceneLogic).toFinishAllListeners()
        expect(sourceConnectSceneLogic.values.credentialsForm.payload.host).toEqual('other.example.com')
        expect(sourceConnectSceneLogic.values.loadedMigrationItemId).toEqual(OTHER_ITEM_ID)
    })

    it('stores credentials for a prefilled item only once the server is confirmed, with the prefill kept', async () => {
        const bodies: Record<string, any>[] = []
        useMocks({
            post: {
                '/api/projects/:team_id/external_data_sources/store_credentials/': async ({ request }) => {
                    bodies.push((await request.json()) as Record<string, any>)
                    return [
                        201,
                        {
                            credential_id: 'ba07775f-8eaf-4d09-aa6f-50e37f17f243',
                            source_type: 'Postgres',
                            created_at: '2026-06-10T00:00:00Z',
                            expires_at: '2026-06-11T00:00:00Z',
                        },
                    ]
                },
            },
        })
        const url = `/data-warehouse/connect?kind=Postgres&migration_id=${MIGRATION_ID}&migration_item_id=${ITEM_ID}`
        await expectLogic(sourceConnectSceneLogic, () => router.actions.push(url)).toFinishAllListeners()
        expect(sourceConnectSceneLogic.values.prefilledFieldRows).toEqual([
            { label: 'Host', value: 'db.example.com' },
            { label: 'Ssh tunnel › Host', value: 'bastion.example.com' },
        ])
        // A changed prefilled value never reaches the API.
        sourceConnectSceneLogic.actions.setCredentialsFormValue(['payload', 'host'], 'elsewhere.example.com')

        await expectLogic(sourceConnectSceneLogic, () => {
            sourceConnectSceneLogic.actions.submitCredentialsForm()
        }).toFinishAllListeners()
        expect(bodies).toEqual([])

        sourceConnectSceneLogic.actions.setPrefillConfirmed(true)
        await expectLogic(sourceConnectSceneLogic, () => {
            sourceConnectSceneLogic.actions.submitCredentialsForm()
        }).toFinishAllListeners()
        expect(bodies).toEqual([
            {
                source_type: 'Postgres',
                payload: { host: 'db.example.com' },
                migration_item_id: ITEM_ID,
            },
        ])
        expect(sourceConnectSceneLogic.values.storedCredential).not.toBeNull()
    })

    it.each([
        [
            'a select left on its default option',
            'Stripe',
            { auth_method: { stripe_secret_key: 'rk_test_example' } },
            { auth_method: { selection: 'api_key', stripe_secret_key: 'rk_test_example' } },
        ],
        [
            'an SSH tunnel turned on and off again',
            'MySQL',
            { host: 'db.example.com', ssh_tunnel: { enabled: false } },
            {
                host: 'db.example.com',
                ssh_tunnel: expect.objectContaining({ enabled: false, host: '', port: '' }),
            },
        ],
        ['untouched fields', 'Slack', {}, {}],
    ])('sends the values the page shows for %s', async (_name, kind, typed, expectedPayload) => {
        const bodies: Record<string, any>[] = []
        useMocks({
            post: {
                '/api/projects/:team_id/external_data_sources/store_credentials/': async ({ request }) => {
                    bodies.push((await request.json()) as Record<string, any>)
                    return [
                        201,
                        {
                            credential_id: 'ba07775f-8eaf-4d09-aa6f-50e37f17f243',
                            source_type: kind,
                            created_at: '2026-06-10T00:00:00Z',
                            expires_at: '2026-06-11T00:00:00Z',
                        },
                    ]
                },
            },
        })
        router.actions.push(`/data-warehouse/connect?kind=${kind}`)
        sourceConnectSceneLogic.actions.setCredentialsFormValue('payload', typed)

        await expectLogic(sourceConnectSceneLogic, () => {
            sourceConnectSceneLogic.actions.submitCredentialsForm()
        }).toFinishAllListeners()

        expect(bodies).toEqual([{ source_type: kind, payload: expectedPayload }])
    })

    it('shows the default of a nested switch once the person turns its group on', () => {
        router.actions.push('/data-warehouse/connect?kind=MySQL')
        sourceConnectSceneLogic.actions.setCredentialsFormValue(
            ['payload', 'ssh_tunnel', 'host'],
            'bastion.example.com'
        )
        sourceConnectSceneLogic.actions.setCredentialsFormValue(['payload', 'ssh_tunnel', 'enabled'], true)

        expect(sourceConnectSceneLogic.values.credentialsForm.payload.ssh_tunnel).toMatchObject({
            enabled: true,
            host: 'bastion.example.com',
            auth: { selection: 'password' },
            require_tls: { enabled: true },
        })
    })

    it('shows the rejection message when the credentials fail validation', async () => {
        const errorToast = jest.spyOn(lemonToast, 'error').mockReturnValue(undefined as any)
        router.actions.push('/data-warehouse/connect?kind=Postgres')
        sourceConnectSceneLogic.actions.setCredentialsFormValue('payload', { host: 'db.example.com' })

        await expectLogic(sourceConnectSceneLogic, () => {
            sourceConnectSceneLogic.actions.submitCredentialsForm()
        }).toFinishAllListeners()

        expect(errorToast).toHaveBeenCalledWith('Could not connect to the database. Check the host, then try again.')
        expect(sourceConnectSceneLogic.values.storedCredential).toBeNull()
        errorToast.mockRestore()
    })

    it.each([
        ['stored', 201, 'warehouse source connection saved', {}],
        ['rejected', 400, 'warehouse source connect failed', { error_class: 'rejected', status_code: 400 }],
        ['server error', 500, 'warehouse source connect failed', { error_class: 'server_error', status_code: 500 }],
    ])('tracks a %s submit from an agent link without what the user typed', async (_name, status, outcome, extra) => {
        jest.spyOn(lemonToast, 'error').mockReturnValue(undefined as any)
        jest.spyOn(posthog, 'captureException').mockReturnValue(undefined as any)
        const capture = jest.spyOn(posthog, 'capture')
        useMocks({
            post: {
                '/api/projects/:team_id/external_data_sources/store_credentials/': () => [
                    status,
                    status === 201
                        ? {
                              credential_id: 'ba07775f-8eaf-4d09-aa6f-50e37f17f243',
                              source_type: 'Postgres',
                              created_at: '2026-06-10T00:00:00Z',
                              expires_at: '2026-06-11T00:00:00Z',
                          }
                        : { message: 'Could not connect to db.example.com.' },
                ],
            },
        })
        router.actions.push('/data-warehouse/connect?kind=postgres&utm_source=wizard')
        sourceConnectSceneLogic.actions.setCredentialsFormValue('payload', { host: 'db.example.com' })

        await expectLogic(sourceConnectSceneLogic, () => {
            sourceConnectSceneLogic.actions.submitCredentialsForm()
        }).toFinishAllListeners()

        const linkProperties = { source_type: 'Postgres', link_source: 'wizard', from_migration: false }
        const connectCalls = capture.mock.calls.filter(([event]) =>
            String(event).startsWith('warehouse source connect')
        )
        expect(connectCalls).toEqual([
            ['warehouse source connect page viewed', linkProperties],
            ['warehouse source connect submitted', linkProperties],
            [outcome, { ...linkProperties, ...extra }],
        ])
        expect(JSON.stringify(connectCalls)).not.toContain('example.com')
        jest.restoreAllMocks()
    })
})
