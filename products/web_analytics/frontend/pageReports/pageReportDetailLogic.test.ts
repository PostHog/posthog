import { expectLogic } from 'kea-test-utils'

import { performQuery } from '~/queries/query'
import { WebPageDirectoryQuery } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'

import { pageReportDetailLogic } from './pageReportDetailLogic'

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
})
