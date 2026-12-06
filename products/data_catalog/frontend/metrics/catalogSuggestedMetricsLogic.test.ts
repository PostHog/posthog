import { router } from 'kea-router'
import posthog from 'posthog-js'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { expectLogic } from '~/test/keaTestUtils'

import type { MetricSuggestionEntryApi, MetricSuggestionListApi } from '../generated/api.schemas'
import { metricsLogic } from '../metricsLogic'
import { metricSuggestionsLogic } from '../metricSuggestionsLogic'
import { catalogMetricsLogic } from './catalogMetricsLogic'
import { catalogSuggestedMetricsLogic } from './catalogSuggestedMetricsLogic'

const entry = (name: string, description: string, people: number, variants: number = 1): MetricSuggestionEntryApi => ({
    name,
    variants: Array.from({ length: variants }, (_, index) => ({
        id: `${name}-${index}`,
        proposal: {
            name,
            description: index === 0 ? description : `Another way to count ${name}.`,
            definition: `SELECT count() FROM events -- ${index}`,
            measures: 1,
            people: people - index,
            views: 4,
            complexity: 1,
            priority: 1,
            built: 5,
            charts: [],
            other_charts: 0,
            surfaces: [],
            agents: null,
        },
    })),
})

const SUGGESTIONS: MetricSuggestionListApi = {
    enabled: true,
    query_access: true,
    results: [
        entry('purchaseRevenue', 'Total purchase amount across all customers.', 9, 3),
        entry('trialStarts', 'How many teams start a trial.', 3),
    ],
}

const LIST_URL = '/api/projects/:team_id/data_catalog/metric_suggestions/'
const SHOWN_EVENT = 'data catalog suggested metrics shown'
const VARIANTS_OPENED_EVENT = 'data catalog suggested metric variants opened'

describe('catalogSuggestedMetricsLogic', () => {
    beforeEach(async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/data_catalog/metrics/': { results: [], next: null },
                '/api/projects/:team_id/data_quality_checks/': { results: [] },
                '/api/projects/:team_id/data_quality_checks/health/': [],
                [LIST_URL]: SUGGESTIONS,
            },
        })
        initKeaTests()
        catalogMetricsLogic.mount()
        await expectLogic(metricSuggestionsLogic).toFinishAllListeners()
    })

    it('narrows the suggestions with the search and hides them behind a filter of the Metrics tab', async () => {
        const logic = catalogSuggestedMetricsLogic()
        logic.mount()
        await expectLogic(metricSuggestionsLogic).toFinishAllListeners()
        expect(logic.values.visibleEntries.map((item) => item.name)).toEqual(['purchaseRevenue', 'trialStarts'])

        metricsLogic.actions.setFilters({ search: 'revenue' })

        expect(logic.values.visibleEntries.map((item) => item.name)).toEqual(['purchaseRevenue'])

        metricsLogic.actions.setFilters({ search: 'customers' })

        expect(logic.values.visibleEntries.map((item) => item.name)).toEqual(['purchaseRevenue'])

        metricsLogic.actions.setFilters({ status: 'proposed' })

        expect(logic.values.visibleEntries).toEqual([])
        expect(logic.values.listState).toBe('hidden')
    })

    it('reports the suggestions one time, and only after the tab shows them', async () => {
        const capture = jest.spyOn(posthog, 'capture').mockImplementation()
        const shownReports = (): unknown[][] => capture.mock.calls.filter(([event]) => event === SHOWN_EVENT)
        metricsLogic.actions.setFilters({ status: 'proposed' })
        catalogSuggestedMetricsLogic.mount()
        await expectLogic(metricSuggestionsLogic).toFinishAllListeners()
        expect(shownReports()).toEqual([])

        metricsLogic.actions.setFilters({ status: 'all' })
        metricsLogic.actions.setFilters({ search: 'revenue' })

        expect(shownReports()).toEqual([[SHOWN_EVENT, { count: 2, variants: 4 }]])
    })

    it('clears the search and the filters for the link that opens the suggestions', async () => {
        metricsLogic.actions.setFilters({ search: 'no such metric', status: 'proposed' })
        catalogMetricsLogic.actions.setChecksFilter('with')
        router.actions.push('/data-catalog', { tab: 'metrics', filter: 'suggested' })
        const logic = catalogSuggestedMetricsLogic()
        logic.mount()
        await expectLogic(metricSuggestionsLogic).toFinishAllListeners()

        expect(router.values.searchParams).toEqual({ tab: 'metrics' })
        expect(logic.values.visibleEntries.map((item) => item.name)).toEqual(['purchaseRevenue', 'trialStarts'])
    })

    it.each([
        ['off for the person', { enabled: false, query_access: false, results: [] }, 'off'],
        ['on with no suggestions', { enabled: true, query_access: true, results: [] }, 'empty'],
        ['on without query access', { enabled: true, query_access: false, results: [] }, 'no_query_access'],
        ['not loaded', [500], 'failed'],
    ])('shows the list state when the list is %s', async (_, response, expected) => {
        useMocks({ get: { [LIST_URL]: response } })
        // The Metrics tab logic that beforeEach mounts loads the list, so a fresh context loads it from this mock.
        initKeaTests()
        const logic = catalogSuggestedMetricsLogic()
        logic.mount()
        await expectLogic(metricSuggestionsLogic).toFinishAllListeners()

        expect(logic.values.listState).toBe(expected)
    })

    it('keeps the variants of an entry under its first row when it opens and when the table sorts', async () => {
        const capture = jest.spyOn(posthog, 'capture').mockImplementation()
        const logic = catalogSuggestedMetricsLogic()
        logic.mount()
        await expectLogic(metricSuggestionsLogic).toFinishAllListeners()
        const rows = (): [string, number, number][] =>
            logic.values.suggestedPage.rows.map((row) => [row.key, row.variantIndex, row.variants])
        expect(rows()).toEqual([
            ['purchaseRevenue-0', 0, 3],
            ['trialStarts-0', 0, 1],
        ])

        logic.actions.toggleVariants('purchaseRevenue')
        logic.actions.setSorting([{ id: 'usage', desc: false }])

        expect(rows()).toEqual([
            ['trialStarts-0', 0, 1],
            ['purchaseRevenue-0', 0, 3],
            ['purchaseRevenue-1', 1, 3],
            ['purchaseRevenue-2', 2, 3],
        ])
        expect(capture).toHaveBeenCalledWith(VARIANTS_OPENED_EVENT, { variants: 3 })

        logic.actions.toggleVariants('purchaseRevenue')

        expect(rows()).toEqual([
            ['trialStarts-0', 0, 1],
            ['purchaseRevenue-0', 0, 3],
        ])
    })

    it('pages whole entries, so that open variants neither change the page count nor split across pages', async () => {
        const entries = [
            entry('purchaseRevenue', 'Total purchase amount.', 9, 3),
            ...['trialStarts', 'signups', 'churnedTeams', 'activeUsers', 'invitesSent'].map((name, index) =>
                entry(name, `How many ${name}.`, 8 - index)
            ),
        ]
        useMocks({ get: { [LIST_URL]: { enabled: true, query_access: true, results: entries } } })
        initKeaTests()
        const logic = catalogSuggestedMetricsLogic()
        logic.mount()
        await expectLogic(metricSuggestionsLogic).toFinishAllListeners()

        logic.actions.toggleVariants('purchaseRevenue')

        expect(logic.values.suggestedPage).toMatchObject({ total: 6, currentPage: 1, pageCount: 2 })
        expect(logic.values.suggestedPage.rows.map((row) => row.key)).toEqual([
            'purchaseRevenue-0',
            'purchaseRevenue-1',
            'purchaseRevenue-2',
            'trialStarts-0',
            'signups-0',
            'churnedTeams-0',
            'activeUsers-0',
        ])

        logic.actions.setPage(2)

        expect(logic.values.suggestedPage.rows.map((row) => row.key)).toEqual(['invitesSent-0'])
    })
})
