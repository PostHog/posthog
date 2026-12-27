import { router } from 'kea-router'
import posthog from 'posthog-js'

import { useMocks } from '~/mocks/jest'
import type { MockResolverInfo } from '~/mocks/utils'
import { initKeaTests } from '~/test/init'
import { expectLogic } from '~/test/keaTestUtils'

import type { SuggestedMetricApi, SuggestedMetricsPageApi } from '../generated/api.schemas'
import { metricsLogic } from '../metricsLogic'
import { catalogMetricsLogic } from './catalogMetricsLogic'
import { catalogSuggestedMetricsLogic } from './catalogSuggestedMetricsLogic'

const suggestion = (name: string, description: string): SuggestedMetricApi => ({
    key: `proposal-${name}`,
    name,
    measure: null,
    description,
    sql: 'SELECT count() FROM events',
    measures: 1,
    outcome: 'uncovered',
    matched_metric_id: null,
    people: 3,
    views: 4,
    built: 5,
    charts: [],
    other_charts: 0,
    surfaces: [],
    agents: null,
    complexity: 1,
    priority: 0,
})

const SUGGESTIONS = [
    suggestion('purchase_revenue', 'Total purchase amount across all customers.'),
    suggestion('trial_starts', 'How many teams start a trial.'),
    ...['seat_additions', 'file_uploads', 'export_runs', 'password_resets', 'dashboard_views'].map((name) =>
        suggestion(name, 'Counts an event.')
    ),
]
const FIRST_PAGE = ['purchase_revenue', 'trial_starts', 'seat_additions', 'file_uploads', 'export_runs']

const SHOWN_EVENT = 'data catalog suggested metrics shown'

describe('catalogSuggestedMetricsLogic', () => {
    let requests: URLSearchParams[]

    function suggestedMetricsPage({ request }: MockResolverInfo): SuggestedMetricsPageApi {
        const params = new URL(request.url).searchParams
        requests.push(params)
        const search = (params.get('search') ?? '').toLowerCase()
        const matching = SUGGESTIONS.filter((row) => `${row.name} ${row.description}`.toLowerCase().includes(search))
        const offset = Number(params.get('offset'))
        return {
            window_start: '2026-10-01T06:00:00Z',
            window_end: '2026-10-29T06:00:00Z',
            computed_at: null,
            count: matching.length,
            results: matching.slice(offset, offset + Number(params.get('limit'))),
            failure_reason: null,
        }
    }

    beforeEach(() => {
        requests = []
        useMocks({
            get: {
                '/api/projects/:team_id/data_catalog/metrics/': { results: [], next: null },
                '/api/projects/:team_id/data_quality_checks/': { results: [] },
                '/api/projects/:team_id/data_quality_checks/health/': [],
                '/api/projects/:team_id/data_catalog/usage/suggested_metrics/': suggestedMetricsPage,
            },
        })
        initKeaTests()
        catalogMetricsLogic.mount()
    })

    it('asks the server for each page and search, and hides the suggestions behind a filter of the Metrics tab', async () => {
        const logic = catalogSuggestedMetricsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.visibleSuggestions.map((row) => row.name)).toEqual(FIRST_PAGE)
        expect(logic.values.visibleCount).toBe(7)

        logic.actions.setPage(2)
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.visibleSuggestions.map((row) => row.name)).toEqual(['password_resets', 'dashboard_views'])
        expect(Object.fromEntries(requests[requests.length - 1])).toEqual({ limit: '5', offset: '5' })

        metricsLogic.actions.setFilters({ search: 'revenue' })
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.visibleSuggestions.map((row) => row.name)).toEqual(['purchase_revenue'])
        expect(Object.fromEntries(requests[requests.length - 1])).toEqual({
            limit: '5',
            offset: '0',
            search: 'revenue',
        })

        metricsLogic.actions.setFilters({ status: 'proposed' })

        expect(logic.values.visibleSuggestions).toEqual([])
    })

    it('loads with the search that the Metrics tab kept, and reports the count of the whole list', async () => {
        const capture = jest.spyOn(posthog, 'capture').mockImplementation()
        metricsLogic.actions.setFilters({ search: 'trial' })
        const logic = catalogSuggestedMetricsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.visibleSuggestions.map((row) => row.name)).toEqual(['trial_starts'])
        expect(capture.mock.calls.filter(([event]) => event === SHOWN_EVENT)).toEqual([[SHOWN_EVENT, { count: 7 }]])
    })

    it('reports the suggestions one time, and only after the tab shows them', async () => {
        const capture = jest.spyOn(posthog, 'capture').mockImplementation()
        const shownReports = (): unknown[][] => capture.mock.calls.filter(([event]) => event === SHOWN_EVENT)
        metricsLogic.actions.setFilters({ status: 'proposed' })
        catalogSuggestedMetricsLogic.mount()
        await expectLogic(catalogSuggestedMetricsLogic).toFinishAllListeners()
        expect(shownReports()).toEqual([])

        metricsLogic.actions.setFilters({ status: 'all' })
        metricsLogic.actions.setFilters({ search: 'revenue' })
        await expectLogic(catalogSuggestedMetricsLogic).toFinishAllListeners()

        expect(shownReports()).toEqual([[SHOWN_EVENT, { count: 7 }]])
    })

    it('clears the search and the filters for the link that opens the suggestions', async () => {
        metricsLogic.actions.setFilters({ search: 'no such metric', status: 'proposed' })
        catalogMetricsLogic.actions.setChecksFilter('with')
        router.actions.push('/data-catalog', { tab: 'metrics', filter: 'suggested' })
        const logic = catalogSuggestedMetricsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(router.values.searchParams).toEqual({ tab: 'metrics' })
        expect(logic.values.visibleSuggestions.map((row) => row.name)).toEqual(FIRST_PAGE)
    })
})
