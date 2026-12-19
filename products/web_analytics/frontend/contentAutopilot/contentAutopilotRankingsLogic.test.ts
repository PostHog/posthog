import { expectLogic } from 'kea-test-utils'

import { initKeaTests } from '~/test/init'

import { aeoPromptsRankings } from '../generated/api'
import { contentAutopilotRankingsLogic } from './contentAutopilotRankingsLogic'
import { EXAMPLE_PROMPT_SET_RANKINGS } from './contentAutopilotStoryFixtures'

jest.mock('../generated/api', () => ({
    aeoPromptsRankings: jest.fn(),
    aeoBrandsList: jest.fn(() => new Promise(() => {})),
    aeoBrandsCompetitorCandidates: jest.fn(() => new Promise(() => {})),
    aeoSetupContext: jest.fn(() => new Promise(() => {})),
}))

const mockRankings = jest.mocked(aeoPromptsRankings)
const RIVAL = 'rival.example.org'

describe('contentAutopilotRankingsLogic', () => {
    let logic: ReturnType<typeof contentAutopilotRankingsLogic.build>

    beforeEach(async () => {
        jest.clearAllMocks()
        initKeaTests()
        mockRankings.mockResolvedValue(EXAMPLE_PROMPT_SET_RANKINGS)
        logic = contentAutopilotRankingsLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadRankingsSuccess'])
    })

    afterEach(() => {
        logic.unmount()
    })

    it.each([
        ['keeps the competitor open while it still has a head-to-head', true, RIVAL],
        ['closes the competitor once new rankings give it no head-to-head', false, null],
    ])('%s', async (_name, keepsHeadToHead, expanded) => {
        logic.actions.toggleCompetitor(RIVAL)
        mockRankings.mockResolvedValueOnce({
            ...EXAMPLE_PROMPT_SET_RANKINGS,
            brands: EXAMPLE_PROMPT_SET_RANKINGS.brands.map((brand) =>
                brand.domain === RIVAL && !keepsHeadToHead ? { ...brand, head_to_head: null } : brand
            ),
        })

        logic.actions.loadRankings()
        await expectLogic(logic)
            .toDispatchActions(['loadRankingsSuccess'])
            .toMatchValues({ expandedCompetitor: expanded })
    })
})
