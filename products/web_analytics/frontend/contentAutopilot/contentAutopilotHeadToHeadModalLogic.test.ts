import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { initKeaTests } from '~/test/init'

import { aeoPromptsHeadToHeadPrompts } from '../generated/api'
import { type HeadToHeadLookup, contentAutopilotHeadToHeadModalLogic } from './contentAutopilotHeadToHeadModalLogic'
import { contentAutopilotLogic } from './contentAutopilotLogic'
import { contentAutopilotPromptDetailLogic } from './contentAutopilotPromptDetailLogic'
import { EXAMPLE_HEAD_TO_HEAD_PROMPTS } from './contentAutopilotStoryFixtures'

jest.mock('../generated/api', () => ({
    aeoPromptsHeadToHeadPrompts: jest.fn(),
    aeoPromptsRetrieve: jest.fn(),
    aeoPromptsStats: jest.fn(),
    aeoPromptsChecks: jest.fn(),
}))

const mockPrompts = jest.mocked(aeoPromptsHeadToHeadPrompts)

const TOPIC: HeadToHeadLookup = {
    domain: 'rival.example.org',
    name: 'rival',
    topic: 'Product analytics',
    dateFrom: '2026-09-01',
    dateTo: '2026-09-30',
    branded: 'non_branded',
    engine: 'claude-web-search',
}

describe('contentAutopilotHeadToHeadModalLogic', () => {
    let logic: ReturnType<typeof contentAutopilotHeadToHeadModalLogic.build>

    beforeEach(() => {
        jest.clearAllMocks()
        initKeaTests()
        logic = contentAutopilotHeadToHeadModalLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
    })

    it('loads the topic with the filters of the rankings it came from, and clears the previous topic', async () => {
        mockPrompts.mockResolvedValue(EXAMPLE_HEAD_TO_HEAD_PROMPTS)

        logic.actions.openHeadToHead(TOPIC)
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ headToHeadPrompts: EXAMPLE_HEAD_TO_HEAD_PROMPTS, headToHeadFailed: false })
        expect(mockPrompts).toHaveBeenCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            brand: 'rival.example.org',
            topic: 'Product analytics',
            date_from: '2026-09-01',
            date_to: '2026-09-30',
            branded: 'non_branded',
            engine: 'claude-web-search',
        })

        logic.actions.openHeadToHead({ ...TOPIC, topic: '', engine: null })
        expect(logic.values.headToHeadPrompts).toBeNull()
        await expectLogic(logic).toFinishAllListeners()
        expect(mockPrompts).toHaveBeenLastCalledWith(
            String(MOCK_DEFAULT_TEAM.id),
            expect.objectContaining({ topic: '' })
        )
        expect(mockPrompts.mock.lastCall?.[1]).not.toHaveProperty('engine')
    })

    it('ignores the answer of a topic the person already left', async () => {
        let resolveFirst: (value: typeof EXAMPLE_HEAD_TO_HEAD_PROMPTS) => void = () => {}
        mockPrompts.mockImplementationOnce(() => new Promise((resolve) => (resolveFirst = resolve)))
        const second = { ...EXAMPLE_HEAD_TO_HEAD_PROMPTS, topic: 'Pricing', prompts: [] }
        mockPrompts.mockResolvedValueOnce(second)

        logic.actions.openHeadToHead(TOPIC)
        logic.actions.openHeadToHead({ ...TOPIC, topic: 'Pricing' })
        resolveFirst(EXAMPLE_HEAD_TO_HEAD_PROMPTS)
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ headToHeadPrompts: second })
    })

    it('ignores the failure of a topic the person already left', async () => {
        let rejectFirst: (error: Error) => void = () => {}
        mockPrompts.mockImplementationOnce(() => new Promise((_, reject) => (rejectFirst = reject)))
        const second = { ...EXAMPLE_HEAD_TO_HEAD_PROMPTS, topic: 'Pricing', prompts: [] }
        let resolveSecond: (value: typeof second) => void = () => {}
        mockPrompts.mockImplementationOnce(() => new Promise((resolve) => (resolveSecond = resolve)))

        logic.actions.openHeadToHead(TOPIC)
        logic.actions.openHeadToHead({ ...TOPIC, topic: 'Pricing' })
        rejectFirst(new Error('boom'))
        await expectLogic(logic).delay(0).toMatchValues({ headToHeadFailed: false, headToHeadPromptsLoading: true })
        resolveSecond(second)
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ headToHeadPrompts: second, headToHeadFailed: false })
    })

    it('marks a failed load so the modal can offer a retry', async () => {
        mockPrompts.mockRejectedValue(new Error('boom'))

        logic.actions.openHeadToHead(TOPIC)
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ headToHeadFailed: true, headToHeadPrompts: null })
    })

    it('closes and opens the prompt on the prompts tab', async () => {
        mockPrompts.mockResolvedValue(EXAMPLE_HEAD_TO_HEAD_PROMPTS)
        logic.actions.openHeadToHead(TOPIC)
        await expectLogic(logic).toFinishAllListeners()
        const promptId = EXAMPLE_HEAD_TO_HEAD_PROMPTS.prompts[0].prompt_id

        await expectLogic(logic, () => {
            logic.actions.openHeadToHeadPrompt(promptId)
        }).toMatchValues({ lookup: null })
        expect(contentAutopilotLogic.values.workspaceTab).toEqual('prompts')
        expect(contentAutopilotPromptDetailLogic.values.promptId).toEqual(promptId)
    })
})
