import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { SourceConfigResponseApi } from 'products/warehouse_sources/frontend/generated/api.schemas'

import { sourceConnectIndexLogic } from './sourceConnectIndexLogic'

const source = (name: string): SourceConfigResponseApi =>
    ({ name, iconPath: '', caption: `Sync your ${name} data.`, fields: [] }) as unknown as SourceConfigResponseApi

const AVAILABLE_SOURCES = { Stripe: source('Stripe'), Supabase: source('Supabase'), Hubspot: source('Hubspot') }

const detected = (kind: string, type: string): Record<string, string> => ({
    kind,
    warehouse_source_type: type,
    first_seen_at: '2026-06-01T00:00:00Z',
    last_seen_at: '2026-06-02T00:00:00Z',
})

describe('sourceConnectIndexLogic', () => {
    let setupBodies: unknown[]
    let setupStatus: number
    let unmount: () => void

    beforeEach(() => {
        setupBodies = []
        setupStatus = 201
        useMocks({
            get: {
                '/api/environments/:team_id/external_data_sources/wizard/': AVAILABLE_SOURCES,
                '/api/projects/:team_id/wizard/scans/detected_sources/': [
                    detected('Stripe', 'Stripe'),
                    detected('Supabase', 'Supabase'),
                    detected('stripe-js', 'Stripe'),
                    detected('NotAWarehouseSource', 'Unknown'),
                    detected('Hubspot', 'Hubspot'),
                ],
                '/api/environments/:team_id/external_data_sources/': {
                    results: [{ id: 'existing', source_type: 'Hubspot' }],
                    count: 1,
                    next: null,
                    previous: null,
                },
            },
            post: {
                '/api/projects/:team_id/external_data_sources/setup/': async ({ request }) => {
                    setupBodies.push(await request.json())
                    return setupStatus === 201
                        ? [201, { id: 'new-source' }]
                        : [400, { message: 'Stripe rejected the key.', code: 'credential_validation_failed' }]
                },
            },
        })
        initKeaTests()
    })

    const mount = (status: number): void => {
        setupStatus = status
        unmount = sourceConnectIndexLogic.mount()
    }

    afterEach(() => unmount())

    it('lists each detected source once, with connected ones left out of the default pick', async () => {
        mount(201)

        await expectLogic(sourceConnectIndexLogic).toFinishAllListeners()
        await expectLogic(sourceConnectIndexLogic).toMatchValues({ loading: false })

        expect(sourceConnectIndexLogic.values.rows.map(({ sourceType, connected }) => [sourceType, connected])).toEqual(
            [
                ['Stripe', false],
                ['Supabase', false],
                ['Hubspot', true],
            ]
        )
        expect(sourceConnectIndexLogic.values.selectedSourceTypes).toEqual(['Stripe', 'Supabase'])

        sourceConnectIndexLogic.actions.toggleSelected('Stripe')

        expect(sourceConnectIndexLogic.values.selectedSourceTypes).toEqual(['Supabase'])
    })

    it.each([
        ['creates the source and marks it connected', 201, true, undefined],
        ['shows why PostHog could not create the source', 400, false, 'Stripe rejected the key.'],
    ])('with a credential the form hands back, %s', async (_name, setupStatus, connected, error) => {
        mount(setupStatus)
        await expectLogic(sourceConnectIndexLogic).toFinishAllListeners()
        sourceConnectIndexLogic.actions.startConnecting(['Stripe', 'Supabase'])

        await expectLogic(sourceConnectIndexLogic, () => {
            router.actions.push('/data-warehouse/connect', { credential_id: 'credential-1', source_type: 'Stripe' })
        }).toFinishAllListeners()

        expect(setupBodies).toEqual([
            { source_type: 'Stripe', payload: { credential_id: 'credential-1' }, created_via: 'web' },
        ])
        expect(router.values.searchParams).toEqual({})
        expect(sourceConnectIndexLogic.values.connectedSourceTypes.has('Stripe')).toBe(connected)
        expect(sourceConnectIndexLogic.values.createErrors['Stripe']).toEqual(error)
        expect(sourceConnectIndexLogic.values.pendingSourceTypes).toEqual(['Supabase'])
    })
})
