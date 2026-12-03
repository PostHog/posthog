import { useMocks } from '~/mocks/jest'
import type { MockResolverInfo } from '~/mocks/utils'
import { initKeaTests } from '~/test/init'
import { expectLogic } from '~/test/keaTestUtils'

import type { SuggestedMetricApi, SuggestedMetricsPageApi, UsageSnapshotApi } from './generated/api.schemas'
import { suggestedMetricsLogic } from './suggestedMetricsLogic'
import { usageLogic } from './usageLogic'

const suggestion = (name: string): SuggestedMetricApi => ({
    key: name,
    name,
    measure: null,
    description: 'Counts an event.',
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

const PROPS = { listKey: 'test', pageSize: 2 }

describe('suggestedMetricsLogic', () => {
    let requests: URLSearchParams[]
    let rows: SuggestedMetricApi[]
    let answer: number | null
    let failureReason: string | null
    let computedAt: string

    function suggestedMetricsPage({ request }: MockResolverInfo): SuggestedMetricsPageApi | [number] {
        const params = new URL(request.url).searchParams
        requests.push(params)
        if (answer !== null) {
            return [answer]
        }
        const offset = Number(params.get('offset'))
        return {
            window_start: '2026-10-01T06:00:00Z',
            window_end: '2026-10-29T06:00:00Z',
            computed_at: computedAt,
            count: rows.length,
            results: rows.slice(offset, offset + Number(params.get('limit'))),
            failure_reason: failureReason,
        }
    }

    async function mounted(): Promise<ReturnType<typeof suggestedMetricsLogic.build>> {
        const logic = suggestedMetricsLogic(PROPS)
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        return logic
    }

    const names = (logic: ReturnType<typeof suggestedMetricsLogic.build>): string[] =>
        logic.values.rows.map((row) => row.name ?? '')

    beforeEach(() => {
        requests = []
        rows = ['a', 'b', 'c', 'd', 'e'].map(suggestion)
        answer = null
        failureReason = null
        computedAt = '2026-10-29T07:00:00Z'
        useMocks({
            get: {
                '/api/projects/:team_id/data_catalog/usage/suggested_metrics/': suggestedMetricsPage,
            },
        })
        initKeaTests()
    })

    it('asks the server for the page and the search, and cuts a search to the length that the server takes', async () => {
        failureReason = 'The scan step timed out.'
        const logic = await mounted()
        expect([names(logic), logic.values.count, logic.values.failureReason]).toEqual([
            ['a', 'b'],
            5,
            'The scan step timed out.',
        ])

        logic.actions.setPage(2)
        await expectLogic(logic).toFinishAllListeners()
        expect([names(logic), Object.fromEntries(requests[requests.length - 1])]).toEqual([
            ['c', 'd'],
            { limit: '2', offset: '2' },
        ])

        logic.actions.setSearch('x'.repeat(250))
        await expectLogic(logic).toFinishAllListeners()
        expect([logic.values.page, requests[requests.length - 1].get('search')]).toEqual([1, 'x'.repeat(200)])
    })

    it('tells a project with no finished scan apart from an empty list', async () => {
        answer = 404
        const logic = await mounted()

        expect([logic.values.suggestions, logic.values.count, logic.values.loadFailed]).toEqual(['none', 0, false])
    })

    it('keeps the last page when a page fails, and loads the asked page when the user tries again', async () => {
        const logic = await mounted()
        answer = 500
        logic.actions.setPage(2)
        await expectLogic(logic).toFinishAllListeners()
        expect([logic.values.loadFailed, names(logic)]).toEqual([true, ['a', 'b']])

        answer = null
        logic.actions.loadSuggestions()
        await expectLogic(logic).toFinishAllListeners()

        expect([logic.values.loadFailed, names(logic)]).toEqual([false, ['c', 'd']])
    })

    it('moves to the last page when the list gets shorter than the page that it shows', async () => {
        const logic = await mounted()
        logic.actions.setPage(3)
        await expectLogic(logic).toFinishAllListeners()

        rows = rows.slice(0, 3)
        logic.actions.loadSuggestions()
        await expectLogic(logic).toFinishAllListeners()

        expect([logic.values.page, names(logic)]).toEqual([2, ['c']])
    })

    it('loads the first page again when the latest scan changes', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/data_catalog/usage/': { results: [] },
                '/api/projects/:team_id/data_catalog/usage/latest/': [404],
                '/api/projects/:team_id/data_catalog/metrics/': { results: [], next: null },
            },
        })
        usageLogic.mount()
        const logic = await mounted()
        logic.actions.setPage(2)
        await expectLogic(logic).toFinishAllListeners()
        const latest = { computed_at: computedAt } as UsageSnapshotApi

        usageLogic.actions.loadLatestSuccess(latest)
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.page).toBe(2)

        computedAt = '2026-11-05T07:00:00Z'
        usageLogic.actions.loadLatestSuccess({ ...latest, computed_at: computedAt })
        await expectLogic(logic).toFinishAllListeners()

        expect([logic.values.page, names(logic)]).toEqual([1, ['a', 'b']])
    })
})
