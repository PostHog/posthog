import { ApiError } from 'lib/api-error'

import { initKeaTests } from '~/test/init'
import { expectLogic } from '~/test/keaTestUtils'

import { dataQualityChecksFailingCountRetrieve } from 'products/data_quality/frontend/generated/api'

import { dataCatalogAttentionLogic } from './dataCatalogAttentionLogic'
import { dataCatalogAttentionRetrieve } from './generated/api'

jest.mock('lib/api', () => ({
    __esModule: true,
    default: {},
    ApiConfig: { getCurrentTeamId: jest.fn(() => 1) },
}))
jest.mock('./generated/api', () => ({ dataCatalogAttentionRetrieve: jest.fn() }))
jest.mock('products/data_quality/frontend/generated/api', () => ({ dataQualityChecksFailingCountRetrieve: jest.fn() }))

describe('dataCatalogAttentionLogic', () => {
    let logic: ReturnType<typeof dataCatalogAttentionLogic.build>

    function mountLogic(): void {
        initKeaTests()
        logic = dataCatalogAttentionLogic()
        logic.mount()
    }

    beforeEach(() => {
        jest.clearAllMocks()
        ;(dataCatalogAttentionRetrieve as jest.Mock).mockResolvedValue({
            pending_review: { metrics: 3, relationships: 0, certifications: 1 },
            failing_models: 4,
        })
        ;(dataQualityChecksFailingCountRetrieve as jest.Mock).mockResolvedValue({ count: 2 })
    })

    afterEach(() => {
        logic.unmount()
    })

    it('counts each tab', async () => {
        mountLogic()

        logic.actions.loadAttention()
        await expectLogic(logic).toDispatchActions(['loadAttentionSuccess'])

        expect(logic.values.tabCounts).toEqual({
            overview: 4,
            tables: 1,
            metrics: 3,
            relationships: 0,
            'data-quality': 2,
        })
        expect(logic.values.totalCount).toEqual(10)
        expect(logic.values.hasFailures).toBe(true)
    })

    it.each([
        ['access denied clears the count', new ApiError('Forbidden', 403), 0],
        ['a server error keeps the last count', new ApiError('Server error', 500), 4],
        ['a timeout keeps the last count', new DOMException('The operation timed out.', 'TimeoutError'), 4],
    ])('on refresh, %s', async (_case, failure, expectedFailingModels) => {
        mountLogic()
        logic.actions.loadAttention()
        await expectLogic(logic).toDispatchActions(['loadAttentionSuccess'])
        ;(dataCatalogAttentionRetrieve as jest.Mock).mockRejectedValue(failure)

        logic.actions.loadAttention()
        await expectLogic(logic).toDispatchActions(['loadAttentionSuccess'])

        expect(logic.values.attention.failingModels).toEqual(expectedFailingModels)
        expect(logic.values.attention.failingChecks).toEqual(2)
    })

    it.each([
        ['the catalog request', dataCatalogAttentionRetrieve],
        ['the failing checks request', dataQualityChecksFailingCountRetrieve],
    ])('on refresh, an empty body from %s keeps the last counts', async (_case, request) => {
        mountLogic()
        logic.actions.loadAttention()
        await expectLogic(logic).toDispatchActions(['loadAttentionSuccess'])
        ;(request as jest.Mock).mockResolvedValue(null)

        logic.actions.loadAttention()
        await expectLogic(logic).toDispatchActions(['loadAttentionSuccess'])

        expect(logic.values.totalCount).toEqual(10)
    })

    it('keeps the last review counts when the server could not read them', async () => {
        mountLogic()
        logic.actions.loadAttention()
        await expectLogic(logic).toDispatchActions(['loadAttentionSuccess'])
        ;(dataCatalogAttentionRetrieve as jest.Mock).mockResolvedValue({ pending_review: null, failing_models: 5 })

        logic.actions.loadAttention()
        await expectLogic(logic).toDispatchActions(['loadAttentionSuccess'])

        expect(logic.values.tabCounts).toEqual({
            overview: 5,
            tables: 1,
            metrics: 3,
            relationships: 0,
            'data-quality': 2,
        })
    })
})
