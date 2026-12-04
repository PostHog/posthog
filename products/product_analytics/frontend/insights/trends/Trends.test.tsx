import '@testing-library/jest-dom'

import { cleanup, configure, fireEvent, screen, waitFor } from '@testing-library/react'

import { useMocks } from '~/mocks/jest'
import {
    Breakdown,
    BreakdownFilter,
    InsightVizNode,
    NodeKind,
    TrendsQueryResponse,
} from '~/queries/schema/schema-general'
import { QueryContext } from '~/queries/types'
import { buildActorsResponse, buildTrendsQuery, personsModal, renderInsight } from '~/test/insight-testing'
import { ChartDisplayType } from '~/types'

const COUNTRY_BREAKDOWN: Breakdown = { property: '$geoip_country_code', type: 'event' }

// Each selector matches only once the area has data, which is when it gets its click handler.
const CLICKABLE_US_COUNTRY = '#US[style*="cursor: pointer"]'
const CLICKABLE_REGION = '.RegionMap__geography[fill^="hsla"]'

const CALIFORNIA_TOPOLOGY = {
    type: 'Topology',
    objects: {
        regions: {
            type: 'GeometryCollection',
            geometries: [{ type: 'Polygon', arcs: [[0]], properties: { iso_3166_2: 'US-CA' } }],
        },
    },
    arcs: [
        [
            [-120, 35],
            [-115, 35],
            [-115, 40],
            [-120, 35],
        ],
    ],
}

// The full InsightViz tree is heavy to mount under jsdom, so the default 1s findBy timeout flakes on CI.
configure({ asyncUtilTimeout: 5000 })
jest.setTimeout(15000)

afterEach(() => {
    personsModal.cleanupAll()
    cleanup()
})

describe('TrendInsight', () => {
    it.each<[string, QueryContext<InsightVizNode> | undefined, string]>([
        ['the context copy', { emptyStateHeading: 'No calls to this flag' }, 'No calls to this flag'],
        ['the default copy', undefined, 'No insight results'],
    ])('an empty table shows %s', async (_name, context, expectedText) => {
        renderInsight({
            query: buildTrendsQuery({ trendsFilter: { display: ChartDisplayType.ActionsTable } }),
            context,
            mocks: {
                additionalMockResponses: [
                    {
                        match: (query) => query.kind === NodeKind.TrendsQuery,
                        response: { results: [] } as unknown as TrendsQueryResponse,
                    },
                ],
            },
        })

        expect(await screen.findByText(expectedText)).toBeInTheDocument()
    })

    it('a region map with no series renders', async () => {
        const { container } = renderInsight({
            query: buildTrendsQuery({
                series: [],
                breakdownFilter: {
                    breakdowns: [
                        { property: '$geoip_country_code', type: 'event' },
                        { property: '$geoip_subdivision_1_code', type: 'event' },
                    ],
                },
                trendsFilter: { display: ChartDisplayType.WorldMap },
            }),
        })

        await waitFor(() => expect(container.querySelector('.RegionMap')).toBeInTheDocument())
    })

    it.each<[string, BreakdownFilter, string | string[], string]>([
        ['a world map', { breakdowns: [COUNTRY_BREAKDOWN] }, ['US'], CLICKABLE_US_COUNTRY],
        [
            'a world map with a legacy breakdown',
            { breakdown: '$geoip_country_code', breakdown_type: 'event' },
            'US',
            CLICKABLE_US_COUNTRY,
        ],
        [
            'a region map',
            { breakdowns: [COUNTRY_BREAKDOWN, { property: '$geoip_subdivision_1_code', type: 'event' }] },
            ['US', 'CA'],
            CLICKABLE_REGION,
        ],
    ])(
        'clicking an area on %s filters the persons modal to it',
        async (_name, breakdownFilter, breakdownValue, area) => {
            let actorsSource: unknown
            useMocks({ get: { '/static/geo/ne_10m_admin_1_states_provinces.json': CALIFORNIA_TOPOLOGY } })
            const { container } = renderInsight({
                query: buildTrendsQuery({ breakdownFilter, trendsFilter: { display: ChartDisplayType.WorldMap } }),
                mocks: {
                    additionalMockResponses: [
                        {
                            match: (query) => query.kind === NodeKind.TrendsQuery,
                            response: {
                                results: [{ label: 'US', breakdown_value: breakdownValue, aggregated_value: 5 }],
                            } as unknown as TrendsQueryResponse,
                        },
                        {
                            match: (query) => query.kind === NodeKind.ActorsQuery,
                            response: (query) => {
                                actorsSource = query.source
                                return buildActorsResponse([])
                            },
                        },
                    ],
                },
            })

            await waitFor(() => expect(container.querySelector(area)).toBeInTheDocument())
            fireEvent.click(container.querySelector(area)!)

            await waitFor(() => expect(actorsSource).toMatchObject({ breakdown: breakdownValue }))
        }
    )
})
