import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'

import {
    ExternalDataDestinationApi,
    ExternalDataJobSinkApi,
} from 'products/warehouse_sources/frontend/generated/api.schemas'

import { JobDestinations } from './JobDestinations'

const WAREHOUSE = {
    id: '01a03e9c-1b76-0000-9079-2a0ee2186dea',
    type: 'PostHogWarehouse',
    name: 'PostHog warehouse',
    config: {},
    integration: null,
    is_posthog_warehouse: true,
} as ExternalDataDestinationApi

const POSTGRES = {
    id: '01a03e9c-1b7c-0000-71ce-5e5d7b04df8f',
    type: 'Postgres',
    name: 'Customer Postgres',
    config: { database: 'analytics', schema: 'customer_sync' },
    integration: 1,
    is_posthog_warehouse: false,
} as ExternalDataDestinationApi

const BY_ID = { [WAREHOUSE.id]: WAREHOUSE, [POSTGRES.id]: POSTGRES }

describe('JobDestinations', () => {
    afterEach(cleanup)

    // The backend snapshots no ids for a run that wrote to the warehouse alone, which is every
    // run on a source nobody has pointed elsewhere. Showing a dash there reads as "went nowhere".
    it.each<[string, Record<string, ExternalDataDestinationApi>]>([
        ['the project has a warehouse row', BY_ID],
        ['the project has never configured a destination', {}],
    ])('shows the warehouse for a run that recorded no destinations when %s', (_, destinationsById) => {
        render(<JobDestinations destinationIds={[]} destinationsById={destinationsById} />)

        expect(screen.getByAltText('PostHog warehouse')).toBeInTheDocument()
        expect(screen.queryByText('—')).not.toBeInTheDocument()
    })

    it('shows a logo for each destination a run recorded', () => {
        render(<JobDestinations destinationIds={[WAREHOUSE.id, POSTGRES.id]} destinationsById={BY_ID} />)

        expect(screen.getByAltText('PostHog warehouse')).toBeInTheDocument()
        expect(screen.getByAltText('Postgres')).toBeInTheDocument()
    })

    test.each([
        { description: 'marked', failedDestinationId: POSTGRES.id, marked: true },
        { description: 'unmarked', failedDestinationId: undefined, marked: false },
        { description: 'another destination marked', failedDestinationId: WAREHOUSE.id, marked: false },
    ])('shows the failure state with the logo $description', ({ failedDestinationId, marked }) => {
        render(
            <JobDestinations
                destinationIds={[POSTGRES.id]}
                destinationsById={{ [POSTGRES.id]: { ...POSTGRES, config: {} } }}
                failedDestinationId={failedDestinationId}
            />
        )

        const logo = screen.getByAltText('Postgres').parentElement!
        if (marked) {
            expect(logo).toHaveClass('rounded', 'ring-2', 'ring-danger')
        } else {
            expect(logo).not.toHaveClass('ring-2')
            expect(logo).not.toHaveClass('ring-danger')
        }
    })

    const sink = (
        destination: ExternalDataDestinationApi,
        status: ExternalDataJobSinkApi['status']
    ): ExternalDataJobSinkApi =>
        ({
            destination_id: destination.id,
            destination_name: destination.name,
            destination_type: destination.type,
            role: 'primary',
            status,
            rows_synced: null,
            latest_error: status === 'failed' ? 'refused' : null,
        }) as ExternalDataJobSinkApi

    test.each([
        { look: 'marked', status: 'failed', ring: true, faded: false },
        { look: 'faded', status: 'cancelled', ring: false, faded: true },
        { look: 'faded', status: 'running', ring: false, faded: true },
        { look: 'plain', status: 'completed', ring: false, faded: false },
    ] as const)('shows a $status sink as $look', ({ status, ring, faded }) => {
        render(
            <JobDestinations
                destinationIds={[WAREHOUSE.id, POSTGRES.id]}
                destinationsById={BY_ID}
                sinks={[sink(WAREHOUSE, 'completed'), sink(POSTGRES, status)]}
            />
        )

        const logo = screen.getByAltText('Postgres').parentElement!
        expect(logo.classList.contains('ring-danger')).toBe(ring)
        expect(logo.classList.contains('opacity-50')).toBe(faded)
        expect(screen.getByAltText('PostHog warehouse').parentElement!).not.toHaveClass('opacity-50')
    })

    it('shows no sink state for a run with one sink', () => {
        render(
            <JobDestinations
                destinationIds={[POSTGRES.id]}
                destinationsById={BY_ID}
                sinks={[sink(POSTGRES, 'running')]}
            />
        )

        expect(screen.getByAltText('Postgres').parentElement!).not.toHaveClass('opacity-50')
    })

    it('stays quiet while the destination lookup is still loading', () => {
        render(<JobDestinations destinationIds={[POSTGRES.id]} destinationsById={{}} loading />)

        expect(screen.getByText('—')).toBeInTheDocument()
    })

    it('says how many destinations a run used once they have been deleted', () => {
        render(<JobDestinations destinationIds={['01a03e9c-0000-0000-0000-000000000000']} destinationsById={BY_ID} />)

        expect(screen.getByText('1 removed')).toBeInTheDocument()
    })
})
