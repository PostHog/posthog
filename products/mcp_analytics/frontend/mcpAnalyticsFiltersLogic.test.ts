import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import api from 'lib/api'
import { dayjs } from 'lib/dayjs'
import { urls } from 'scenes/urls'

import { initKeaTests } from '~/test/init'
import { AnyPropertyFilter, PropertyFilterType, PropertyOperator } from '~/types'

import { MCP_ANALYTICS_FILTER_ROUTES, mcpAnalyticsFiltersLogic } from './mcpAnalyticsFiltersLogic'
import { mcpToolQualityUrlWithDates, mcpToolReportUrl } from './mcpAnalyticsToolQualityLogic'
import { mcpFacetsLogic } from './mcpFacetsLogic'

const EVENT_FILTER: AnyPropertyFilter = {
    key: '$mcp_tool_name',
    value: ['create_insight'],
    operator: PropertyOperator.Exact,
    type: PropertyFilterType.Event,
}

describe('mcpAnalyticsFiltersLogic', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        jest.restoreAllMocks()
    })

    // The 90-day lists must stay off the page load, and turning on their filter must still load what it filters by.
    it.each([
        ['isNew', 'first_seen', [['new_tool', dayjs().toISOString()]], { key: '$mcp_tool_name', value: ['new_tool'] }],
        ['gaveFeedback', '$mcp_missing_capability', [['session-1']], { key: '$session_id', value: ['session-1'] }],
    ] as const)('loads the %s list only once its filter is on', async (flag, queryMarker, rows, expectedFilter) => {
        const query = jest
            .spyOn(api, 'query')
            .mockImplementation(async (node: any) => ({ results: node.query.includes(queryMarker) ? rows : [] }) as any)
        const listQueries = (): number =>
            query.mock.calls.filter(([node]: any[]) => node.query.includes(queryMarker)).length
        router.actions.push(urls.mcpAnalyticsDashboard())
        const logic = mcpAnalyticsFiltersLogic()
        logic.mount()
        await expectLogic(mcpFacetsLogic).toFinishAllListeners()
        expect(listQueries()).toBe(0)

        logic.actions.setFacetFilters({ [flag]: true })
        await expectLogic(mcpFacetsLogic).toFinishAllListeners()

        expect(listQueries()).toBe(1)
        expect(logic.values.queryFilters.properties).toContainEqual(expect.objectContaining(expectedFilter))
    })

    it('syncs property filters to the URL and clears the param when emptied', async () => {
        router.actions.push(urls.mcpAnalyticsDashboard())
        const logic = mcpAnalyticsFiltersLogic()
        logic.mount()

        await expectLogic(logic, () => {
            logic.actions.setPropertyFilters([EVENT_FILTER])
        }).toFinishAllListeners()
        expect(router.values.searchParams.properties).toEqual([EVENT_FILTER])

        await expectLogic(logic, () => {
            logic.actions.setPropertyFilters([])
        }).toFinishAllListeners()
        expect(router.values.searchParams.properties).toBeUndefined()
    })

    it('keeps an explicit test-account override in the URL and drops it when following the team default', async () => {
        router.actions.push(urls.mcpAnalyticsDashboard())
        const logic = mcpAnalyticsFiltersLogic()
        logic.mount()

        await expectLogic(logic, () => {
            logic.actions.setFilterTestAccounts(false)
        }).toFinishAllListeners()
        expect(router.values.searchParams.filter_test_accounts).toBe(false)

        await expectLogic(logic, () => {
            logic.actions.setFilterTestAccounts(null)
        }).toFinishAllListeners()
        expect(router.values.searchParams.filter_test_accounts).toBeUndefined()
    })

    it.each(MCP_ANALYTICS_FILTER_ROUTES.map((route) => [route.replace(':toolName', 'create_insight')]))(
        'hydrates the filters from the URL on %s',
        async (route) => {
            router.actions.push(route, { properties: [EVENT_FILTER], filter_test_accounts: true })
            const logic = mcpAnalyticsFiltersLogic()
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.propertyFilters).toEqual([EVENT_FILTER])
            expect(logic.values.filterTestAccounts).toBe(true)
        }
    )

    it('follows the team test_account_filters_default_checked setting until the user toggles', async () => {
        initKeaTests(true, { ...MOCK_DEFAULT_TEAM, test_account_filters_default_checked: true })
        router.actions.push(urls.mcpAnalyticsDashboard())
        const logic = mcpAnalyticsFiltersLogic()
        logic.mount()

        expect(logic.values.filterTestAccounts).toBe(true)
        logic.actions.setFilterTestAccounts(false)
        expect(logic.values.filterTestAccounts).toBe(false)
    })

    it.each(['1', 'invalid'])(
        'ignores an invalid test-account URL value (%s) and follows the team default',
        (value) => {
            initKeaTests(true, { ...MOCK_DEFAULT_TEAM, test_account_filters_default_checked: true })
            router.actions.push(urls.mcpAnalyticsDashboard(), { filter_test_accounts: value })
            const logic = mcpAnalyticsFiltersLogic()
            logic.mount()

            expect(logic.values.filterTestAccountsOverride).toBeNull()
            expect(logic.values.filterTestAccounts).toBe(true)
        }
    )

    it('preserves shared filters when opening and leaving a tool report', () => {
        router.actions.push(urls.mcpAnalyticsToolQuality(), {
            properties: [EVENT_FILTER],
            filter_test_accounts: false,
        })

        router.actions.push(mcpToolReportUrl('create_insight', { dateFrom: '-7d', dateTo: null }))
        expect(router.values.searchParams).toMatchObject({
            properties: [EVENT_FILTER],
            filter_test_accounts: false,
            date_from: '-7d',
        })

        router.actions.push(mcpToolQualityUrlWithDates({ dateFrom: '-7d', dateTo: null }))
        expect(router.values.searchParams).toMatchObject({
            properties: [EVENT_FILTER],
            filter_test_accounts: false,
            date_from: '-7d',
        })
    })
})
