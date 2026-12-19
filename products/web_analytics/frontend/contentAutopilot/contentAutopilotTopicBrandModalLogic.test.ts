import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { initKeaTests } from '~/test/init'

import { aeoPromptsTopicBrandPrompts } from '../generated/api'
import { contentAutopilotLogic } from './contentAutopilotLogic'
import { contentAutopilotPromptDetailLogic } from './contentAutopilotPromptDetailLogic'
import { EXAMPLE_TOPIC_BRAND_PROMPTS } from './contentAutopilotStoryFixtures'
import { type TopicBrandLookup, contentAutopilotTopicBrandModalLogic } from './contentAutopilotTopicBrandModalLogic'

jest.mock('../generated/api', () => ({
    aeoPromptsTopicBrandPrompts: jest.fn(),
    aeoPromptsRetrieve: jest.fn(),
    aeoPromptsStats: jest.fn(),
    aeoPromptsChecks: jest.fn(),
}))

const mockPrompts = jest.mocked(aeoPromptsTopicBrandPrompts)

const CELL: TopicBrandLookup = {
    topic: 'Session replay',
    domain: 'rival.example.org',
    label: 'rival.example.org',
    dateFrom: '2026-09-01',
    dateTo: '2026-09-30',
    branded: 'non_branded',
    engine: 'claude-web-search',
    rankingsTopic: null,
}

describe('contentAutopilotTopicBrandModalLogic', () => {
    let logic: ReturnType<typeof contentAutopilotTopicBrandModalLogic.build>

    beforeEach(() => {
        jest.clearAllMocks()
        initKeaTests()
        logic = contentAutopilotTopicBrandModalLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
    })

    it('loads the cell with the filters of the rankings it came from', async () => {
        mockPrompts.mockResolvedValue(EXAMPLE_TOPIC_BRAND_PROMPTS)

        logic.actions.openTopicBrand(CELL, 'visibility')
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ topicBrandPrompts: EXAMPLE_TOPIC_BRAND_PROMPTS, topicBrandFailed: false })
        expect(mockPrompts).toHaveBeenCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            brand: 'rival.example.org',
            brand_topic: 'Session replay',
            date_from: '2026-09-01',
            date_to: '2026-09-30',
            branded: 'non_branded',
            engine: 'claude-web-search',
        })

        logic.actions.openTopicBrand({ ...CELL, topic: '', engine: null, rankingsTopic: '' }, 'position')
        expect(logic.values.topicBrandPrompts).toBeNull()
        await expectLogic(logic).toFinishAllListeners()
        expect(mockPrompts).toHaveBeenLastCalledWith(
            String(MOCK_DEFAULT_TEAM.id),
            expect.objectContaining({ brand_topic: '', topic: '' })
        )
        expect(mockPrompts.mock.lastCall?.[1]).not.toHaveProperty('engine')
    })

    it('ignores the answer of a cell the person already left', async () => {
        let resolveFirst: (value: typeof EXAMPLE_TOPIC_BRAND_PROMPTS) => void = () => {}
        mockPrompts.mockImplementationOnce(() => new Promise((resolve) => (resolveFirst = resolve)))
        const second = { ...EXAMPLE_TOPIC_BRAND_PROMPTS, domain: 'metrics.example.net', prompts: [] }
        mockPrompts.mockResolvedValueOnce(second)

        logic.actions.openTopicBrand(CELL, 'visibility')
        logic.actions.openTopicBrand({ ...CELL, domain: 'metrics.example.net' }, 'visibility')
        resolveFirst(EXAMPLE_TOPIC_BRAND_PROMPTS)
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ topicBrandPrompts: second })
    })

    it('ignores the failure of a cell the person already left', async () => {
        let rejectFirst: (error: Error) => void = () => {}
        mockPrompts.mockImplementationOnce(() => new Promise((_, reject) => (rejectFirst = reject)))
        const second = { ...EXAMPLE_TOPIC_BRAND_PROMPTS, domain: 'metrics.example.net', prompts: [] }
        let resolveSecond: (value: typeof second) => void = () => {}
        mockPrompts.mockImplementationOnce(() => new Promise((resolve) => (resolveSecond = resolve)))

        logic.actions.openTopicBrand(CELL, 'visibility')
        logic.actions.openTopicBrand({ ...CELL, domain: 'metrics.example.net' }, 'visibility')
        rejectFirst(new Error('boom'))
        await expectLogic(logic).delay(0).toMatchValues({ topicBrandFailed: false, topicBrandPromptsLoading: true })
        resolveSecond(second)
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ topicBrandPrompts: second, topicBrandFailed: false })
    })

    it('marks a failed load so the modal can offer a retry', async () => {
        mockPrompts.mockRejectedValue(new Error('boom'))

        logic.actions.openTopicBrand(CELL, 'visibility')
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ topicBrandFailed: true, topicBrandPrompts: null })
    })

    it('closes and opens the prompt on the prompts tab', async () => {
        mockPrompts.mockResolvedValue(EXAMPLE_TOPIC_BRAND_PROMPTS)
        logic.actions.openTopicBrand(CELL, 'visibility')
        await expectLogic(logic).toFinishAllListeners()

        await expectLogic(logic, () => {
            logic.actions.openTopicBrandPrompt(EXAMPLE_TOPIC_BRAND_PROMPTS.prompts[0].prompt_id)
        })
            .toDispatchActions([
                'closeTopicBrand',
                contentAutopilotLogic.actionTypes.setWorkspaceTab,
                contentAutopilotPromptDetailLogic.actionTypes.openPromptDetail,
            ])
            .toMatchValues({ lookup: null })
        expect(contentAutopilotLogic.values.workspaceTab).toEqual('prompts')
        expect(contentAutopilotPromptDetailLogic.values.promptId).toEqual(
            EXAMPLE_TOPIC_BRAND_PROMPTS.prompts[0].prompt_id
        )
    })
})
