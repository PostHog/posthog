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

const EXISTING_SOURCES = { results: [{ id: 'existing', source_type: 'Hubspot' }], count: 1, next: null, previous: null }

describe('sourceConnectIndexLogic', () => {
    let unmount: () => void

    beforeEach(() => {
        useMocks({
            get: {
                '/api/environments/:team_id/external_data_sources/wizard/': AVAILABLE_SOURCES,
                '/api/projects/:team_id/wizard/discovery/detected_sources/': [
                    detected('Stripe', 'Stripe'),
                    detected('Supabase', 'Supabase'),
                    detected('stripe-js', 'Stripe'),
                    detected('NotAWarehouseSource', 'Unknown'),
                    detected('Hubspot', 'Hubspot'),
                ],
                '/api/environments/:team_id/external_data_sources/': EXISTING_SOURCES,
            },
        })
        initKeaTests()
    })

    afterEach(() => unmount())

    it('lists each detected source once, with connected ones left out of the default pick', async () => {
        unmount = sourceConnectIndexLogic.mount()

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
        ['the source catalog', '/api/environments/:team_id/external_data_sources/wizard/', AVAILABLE_SOURCES],
        ['the connected sources', '/api/environments/:team_id/external_data_sources/', EXISTING_SOURCES],
    ])(
        'shows an error instead of an empty list when %s fails to load, until a retry loads it',
        async (_name, url, body) => {
            let requests = 0
            useMocks({ get: { [url]: () => (requests++ === 0 ? [500, { detail: 'Server error.' }] : [200, body]) } })
            unmount = sourceConnectIndexLogic.mount()
            await expectLogic(sourceConnectIndexLogic).toFinishAllListeners()

            expect(sourceConnectIndexLogic.values.loadFailed).toBe(true)

            sourceConnectIndexLogic.actions.retryLoad()
            await expectLogic(sourceConnectIndexLogic).toFinishAllListeners()

            expect(sourceConnectIndexLogic.values.loadFailed).toBe(false)
            expect(sourceConnectIndexLogic.values.selectedSourceTypes).toEqual(['Stripe', 'Supabase'])
        }
    )

    it('sends the person to the form of each picked source in turn', async () => {
        unmount = sourceConnectIndexLogic.mount()
        await expectLogic(sourceConnectIndexLogic).toFinishAllListeners()

        sourceConnectIndexLogic.actions.startConnecting(['Stripe', 'Supabase'])

        expect(router.values.location.pathname).toMatch(/\/data-warehouse\/connect\/Stripe$/)
        expect(router.values.searchParams).toMatchObject({ return_to: 'index' })
        expect(sourceConnectIndexLogic.values.pendingSourceTypes).toEqual(['Stripe', 'Supabase'])
    })
})
