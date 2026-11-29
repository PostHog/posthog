import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { PageReportTab, pageReportsLogic } from 'scenes/web-analytics/pageReportsLogic'

import { performQuery } from '~/queries/query'
import { NodeKind, WebAgentAnalyticsQueryType } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'

import { pageAudienceCompareLogic } from './pageAudienceCompareLogic'

jest.mock('~/queries/query', () => ({
    performQuery: jest.fn().mockResolvedValue({ columns: [], results: [] }),
}))

const mockPerformQuery = performQuery as jest.Mock
const PAGE = { pageKey: 'docs.example.com/docs/start', pageUrl: 'https://docs.example.com/docs/start' }

const compareQueries = (): Record<string, unknown>[] =>
    mockPerformQuery.mock.calls
        .map(([query]) => query)
        .filter((query) => query.kind === NodeKind.WebAgentAnalyticsQuery)

describe('pageAudienceCompareLogic', () => {
    beforeEach(() => {
        initKeaTests()
        mockPerformQuery.mockClear()
        pageReportsLogic.mount()
    })

    const mountWith = (flag: boolean, tab: PageReportTab): ReturnType<typeof pageAudienceCompareLogic> => {
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.WEB_ANALYTICS_AGENTS_VS_HUMANS]: flag })
        pageReportsLogic.actions.setPageReportTab(tab)
        const logic = pageAudienceCompareLogic(PAGE)
        logic.mount()
        return logic
    }

    it('loads the page row and its not found paths on the AI tab', async () => {
        const logic = mountWith(true, PageReportTab.AI)

        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ compare: expect.any(Object) })

        expect(compareQueries()).toEqual([
            expect.objectContaining({ queryType: WebAgentAnalyticsQueryType.PageAudience, pageKeys: [PAGE.pageKey] }),
            expect.objectContaining({
                queryType: WebAgentAnalyticsQueryType.PageNotFoundPaths,
                pageKeys: [PAGE.pageKey],
            }),
        ])
    })

    it.each([
        { name: 'the flag is off', flag: false, tab: PageReportTab.AI },
        { name: 'another tab is open', flag: true, tab: PageReportTab.Overview },
    ])('runs no query when $name', async ({ flag, tab }) => {
        const logic = mountWith(flag, tab)

        await expectLogic(logic).toFinishAllListeners()

        expect(compareQueries()).toEqual([])
    })
})
