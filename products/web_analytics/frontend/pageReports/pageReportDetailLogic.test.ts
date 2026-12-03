import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { pageReportsLogic } from 'scenes/web-analytics/pageReportsLogic'

import { performQuery } from '~/queries/query'
import { WebPageDirectoryQuery } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'

import { pageReportDetailLogic } from './pageReportDetailLogic'
import { pageReportSiteLogic } from './pageReportSiteLogic'

jest.mock('~/queries/query', () => ({
    performQuery: jest.fn(),
}))

const mockPerformQuery = performQuery as jest.Mock

const PAGE = 'example.com/pricing'

describe('pageReportDetailLogic', () => {
    beforeEach(() => {
        initKeaTests()
        mockPerformQuery.mockReset()
    })

    it('finishes loading when the page has no rows in the selected range', async () => {
        mockPerformQuery.mockImplementation(async (query: WebPageDirectoryQuery) =>
            query.pageKeys?.length
                ? { results: [] }
                : { results: [], siteTotals: { visitors: { current: 5000 }, serverLogs: 0 } }
        )
        const logic = pageReportDetailLogic({ pageKey: PAGE, pageUrl: `https://${PAGE}` })
        logic.mount()

        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.pageMetrics).toEqual({ page: PAGE, visitors: { current: 0 } })
        expect(logic.values.healthCards.map((card) => card.status)).toEqual(['no_data', 'not_set_up', 'no_data'])
    })

    it('reuses the site-wide numbers when a second page opens with the same filters', async () => {
        mockPerformQuery.mockImplementation(async () => ({ results: [], siteTotals: { visitors: { current: 5000 } } }))
        const siteQueries = (): number =>
            mockPerformQuery.mock.calls.filter(([query]) => (query as WebPageDirectoryQuery).pageKeys?.length === 0)
                .length
        pageReportSiteLogic.mount()

        const first = pageReportDetailLogic({ pageKey: PAGE, pageUrl: `https://${PAGE}` })
        first.mount()
        await expectLogic(first).toFinishAllListeners()
        const queriesAfterFirstPage = siteQueries()
        first.unmount()

        const second = pageReportDetailLogic({ pageKey: 'example.com/docs', pageUrl: 'https://example.com/docs' })
        second.mount()
        await expectLogic(second).toFinishAllListeners()

        expect(queriesAfterFirstPage).toEqual(3)
        expect(siteQueries()).toEqual(3)
        expect(second.values.siteTotals).toEqual(expect.objectContaining({ visitors: { current: 5000 } }))
    })

    it.each([
        { name: 'matches any host for a bare hostless link', pageHasNoHost: false, matchesHost: false },
        { name: 'matches only hostless traffic for a marked page', pageHasNoHost: true, matchesHost: true },
    ])('$name in the AI crawler breakdown', async ({ pageHasNoHost, matchesHost }) => {
        mockPerformQuery.mockImplementation(async () => ({ results: [] }))
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.WEB_ANALYTICS_PAGE_REPORTS_DIRECTORY], {
            [FEATURE_FLAGS.WEB_ANALYTICS_PAGE_REPORTS_DIRECTORY]: true,
        })
        pageReportsLogic.mount()
        pageReportsLogic.actions.setPageHasNoHost(pageHasNoHost)
        const logic = pageReportDetailLogic({ pageKey: '/pricing', pageUrl: '/pricing' })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        const query = (logic.values.aiCrawlersQuery.source as { query: string }).query

        expect(query.includes("concat(coalesce(properties.$host, '')")).toEqual(matchesHost)
        expect(query).toContain("= '/pricing'")
    })
})
