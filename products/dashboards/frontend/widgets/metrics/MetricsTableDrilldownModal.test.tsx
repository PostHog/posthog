jest.unmock('lib/utils/concurrencyController')

import { cleanup, render, waitFor } from '@testing-library/react'

import { useMocks } from '~/mocks/jest'
import { MetricsQueryRenderer } from '~/queries/Query/queryNodeRenderers'
import { initKeaTests } from '~/test/init'

import { MetricsTableDrilldownModal } from './MetricsTableDrilldownModal'

describe('MetricsTableDrilldownModal', () => {
    beforeAll(() => MetricsQueryRenderer.preload())
    beforeEach(() => initKeaTests())
    afterEach(() => cleanup())

    it('loads six charts with bounded concurrency, retains them until a refresh, and reclaims slots a closed row holds', async () => {
        const pending: (() => void)[] = []
        let blockResponses = true
        let queryCalls = 0
        let inFlight = 0
        let maxInFlight = 0
        let cancelledQueries = 0
        useMocks({
            delete: {
                '/api/projects/:team_id/query/:id/': () => {
                    cancelledQueries++
                    return [204]
                },
            },
            post: {
                '/api/environments/:team_id/query/:kind': async () => {
                    queryCalls++
                    maxInFlight = Math.max(maxInFlight, ++inFlight)
                    if (blockResponses) {
                        await new Promise<void>((resolve) => pending.push(resolve))
                    }
                    inFlight--
                    return [200, { results: [] }]
                },
            },
        })
        const modal = (
            <MetricsTableDrilldownModal
                config={{
                    groupBy: 'service.name',
                    dateRange: { date_from: '-1h' },
                    orderByColumn: 0,
                    orderDirection: 'DESC',
                    limit: 50,
                    columns: Array.from({ length: 6 }, (_, index) => ({
                        label: `Metric ${index}`,
                        metricName: `metric_${index}`,
                        aggregation: 'sum',
                    })),
                }}
                names={['example-service']}
                labelValues={[['example-service']]}
                resultsKey="1-0"
                onClose={() => {}}
            />
        )
        const { rerender, getAllByText } = render(modal)
        try {
            await waitFor(() => expect(queryCalls).toBe(3))
            for (let expectedCalls = 4; expectedCalls <= 6; expectedCalls++) {
                pending.shift()!()
                await waitFor(() => expect(queryCalls).toBe(expectedCalls))
            }
        } finally {
            blockResponses = false
            pending.forEach((resolve) => resolve())
        }
        await waitFor(() => expect(document.querySelector('.Spinner')).toBeNull())
        expect(maxInFlight).toBe(3)
        expect(queryCalls).toBe(6)

        rerender(<MetricsTableDrilldownModal {...modal.props} names={[]} labelValues={[]} />)
        rerender(modal)
        await waitFor(() => expect(getAllByText('No data for this metric in the selected range.')).toHaveLength(6))
        expect(queryCalls).toBe(6)

        rerender(<MetricsTableDrilldownModal {...modal.props} resultsKey="1-1" />)
        await waitFor(() => expect(queryCalls).toBe(12))
        await waitFor(() => expect(document.querySelector('.Spinner')).toBeNull())

        const showRow = (name?: string): void =>
            rerender(
                <MetricsTableDrilldownModal
                    {...modal.props}
                    resultsKey="1-1"
                    names={name ? [name] : []}
                    labelValues={name ? [[name]] : []}
                />
            )
        blockResponses = true
        try {
            showRow('other-service')
            await waitFor(() => expect(queryCalls).toBe(15))
            showRow()
            showRow('third-service')
            await waitFor(() => expect(queryCalls).toBe(18))
            expect(cancelledQueries).toBe(6)
        } finally {
            blockResponses = false
            pending.forEach((resolve) => resolve())
        }
    })
})
