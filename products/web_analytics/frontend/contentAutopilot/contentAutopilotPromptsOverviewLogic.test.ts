import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { ApiError } from 'lib/api-error'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import type { HogQLQuery } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'

import {
    aeoEnginesLastRun,
    aeoEnginesList,
    aeoPromptsList,
    aeoPromptsOverview,
    aeoPromptsPartialUpdate,
    aeoPromptsRetrieve,
    aeoPromptsTopics,
} from '../generated/api'
import { aiVisibilityDataFreshnessLogic } from './aiVisibilityDataFreshnessLogic'
import { contentAutopilotFiltersLogic } from './contentAutopilotFiltersLogic'
import { contentAutopilotLogic } from './contentAutopilotLogic'
import { contentAutopilotPromptDetailLogic } from './contentAutopilotPromptDetailLogic'
import { contentAutopilotPromptsLogic } from './contentAutopilotPromptsLogic'
import { contentAutopilotPromptsOverviewLogic } from './contentAutopilotPromptsOverviewLogic'
import { EXAMPLE_PROMPT_SET_OVERVIEW, EXAMPLE_PROMPT_TOPICS, EXAMPLE_PROMPTS } from './contentAutopilotStoryFixtures'

jest.mock('../generated/api', () => ({
    aeoEnginesLastRun: jest.fn(),
    aeoEnginesList: jest.fn(),
    aeoPromptsList: jest.fn(),
    aeoPromptsTopics: jest.fn(),
    aeoPromptsPartialUpdate: jest.fn(),
    aeoPromptsOverview: jest.fn(),
    aeoPromptsRetrieve: jest.fn(),
    aeoPromptsStats: jest.fn(),
    aeoPromptsChecks: jest.fn(),
}))

const mockOverview = jest.mocked(aeoPromptsOverview)

describe('contentAutopilotPromptsOverviewLogic', () => {
    let logic: ReturnType<typeof contentAutopilotPromptsOverviewLogic.build>

    beforeEach(() => {
        jest.clearAllMocks()
        // The branded segment persists in local storage, so a choice made in one test must not leak into the next.
        localStorage.clear()
        initKeaTests()
        jest.mocked(aeoPromptsList).mockResolvedValue({
            count: 1,
            next: null,
            previous: null,
            results: EXAMPLE_PROMPTS,
        })
        jest.mocked(aeoPromptsTopics).mockResolvedValue(EXAMPLE_PROMPT_TOPICS)
        mockOverview.mockResolvedValue(EXAMPLE_PROMPT_SET_OVERVIEW)
    })

    afterEach(() => {
        logic?.unmount()
    })

    it('loads the overview on mount and builds the queries from its window', async () => {
        logic = contentAutopilotPromptsOverviewLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners().toMatchValues({
            overview: EXAMPLE_PROMPT_SET_OVERVIEW,
            overviewError: null,
            hasChecks: true,
        })
        expect(mockOverview).toHaveBeenCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            date_from: '-30d',
            branded: 'non_branded',
        })
        expect(logic.values.visibilityQuery?.source.values).toEqual({
            window_start: '2026-09-01 00:00:00',
            window_end: '2026-10-01 00:00:00',
            brand_pattern: '\\b(example)\\b',
        })
        // The legend shows the engine's display name, built into the SQL from the shared label map.
        expect(logic.values.visibilityQuery?.source.query).toContain("engine = 'claude-web-search', 'Anthropic API'")
        expect(logic.values.sourcesQuery?.source).toMatchObject({ values: { window_start: '2026-09-01 00:00:00' } })
    })

    it.each([
        ['all', ['example'], null],
        ['branded', ['example'], 'AND match(lower(prompt_text), {brand_pattern})'],
        ['non_branded', ['example'], 'AND NOT match(lower(prompt_text), {brand_pattern})'],
        ['branded', [], 'AND false'],
        ['non_branded', [], null],
    ] as const)(
        'reloads the %s segment with brand names %j and filters the set queries the same way',
        async (segment, brandNames, where) => {
            mockOverview.mockImplementation(async (_, params) => ({
                ...EXAMPLE_PROMPT_SET_OVERVIEW,
                brand_names: [...brandNames],
                branded: params?.branded ?? 'all',
            }))
            logic = contentAutopilotPromptsOverviewLogic()
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()

            contentAutopilotFiltersLogic.actions.setBrandedSegment(segment, 'overview')
            await expectLogic(logic).toDispatchActions(['loadPromptSetOverviewSuccess']).toFinishAllListeners()

            expect(mockOverview).toHaveBeenLastCalledWith(String(MOCK_DEFAULT_TEAM.id), {
                date_from: '-30d',
                branded: segment,
            })
            const queries = [logic.values.visibilityQuery?.source, logic.values.sourcesQuery?.source].map(
                (source) => (source as HogQLQuery).query
            )
            for (const query of queries) {
                if (where) {
                    expect(query).toContain(where)
                } else {
                    expect(query).not.toContain('prompt_text')
                    expect(query).not.toContain('AND false')
                }
            }
        }
    )

    it('reads the last run time again when a filter change reloads the overview', async () => {
        jest.mocked(aeoEnginesList).mockResolvedValue([])
        jest.mocked(aeoEnginesLastRun).mockResolvedValue({ ended_at: '2026-09-30T06:00:00Z' })
        const freshness = aiVisibilityDataFreshnessLogic()
        freshness.mount()
        logic = contentAutopilotPromptsOverviewLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        await expectLogic(freshness).toFinishAllListeners()
        jest.mocked(aeoEnginesLastRun).mockResolvedValue({ ended_at: '2026-09-30T12:00:00Z' })

        contentAutopilotFiltersLogic.actions.setBrandedSegment('all', 'overview')
        await expectLogic(logic).toDispatchActions(['loadPromptSetOverviewSuccess']).toFinishAllListeners()

        await expectLogic(freshness)
            .toFinishAllListeners()
            .toMatchValues({ lastRun: { ended_at: '2026-09-30T12:00:00Z' } })
        freshness.unmount()
    })

    it('keeps the chosen segment after the logic mounts again', async () => {
        logic = contentAutopilotPromptsOverviewLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        contentAutopilotFiltersLogic.actions.setBrandedSegment('all', 'overview')
        await expectLogic(logic).toFinishAllListeners()
        logic.unmount()

        initKeaTests()
        logic = contentAutopilotPromptsOverviewLogic()
        logic.mount()
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ filters: expect.objectContaining({ branded: 'all' }) })
        expect(mockOverview).toHaveBeenLastCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            date_from: '-30d',
            branded: 'all',
        })
    })

    it.each([
        ['forbidden', new ApiError('This feature is not available.', 403)],
        ['failed', new ApiError('Server error', 500)],
    ])('reports a %s error when the overview fails to load', async (expected, error) => {
        mockOverview.mockRejectedValue(error)
        silenceKeaLoadersErrors()
        try {
            logic = contentAutopilotPromptsOverviewLogic()
            logic.mount()
            await expectLogic(logic).toFinishAllListeners().toMatchValues({ overviewError: expected, overview: null })
        } finally {
            resumeKeaLoadersErrors()
        }
    })

    it('keeps the overview when a superseded request fails', async () => {
        let rejectFirst: (error: Error) => void = () => {}
        mockOverview.mockImplementationOnce(
            () =>
                new Promise((_, reject) => {
                    rejectFirst = reject
                })
        )
        logic = contentAutopilotPromptsOverviewLogic()
        logic.mount()
        logic.actions.loadPromptSetOverview()
        await expectLogic(logic)
            .toDispatchActions(['loadPromptSetOverviewSuccess'])
            .toMatchValues({ overview: EXAMPLE_PROMPT_SET_OVERVIEW })

        rejectFirst(new ApiError('Server error', 500))
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ overview: EXAMPLE_PROMPT_SET_OVERVIEW, overviewError: null })
    })

    it('narrows the overview, its tiles and the prompt list to a topic picked from the table, and clears it when the topic is picked again in any letter case', async () => {
        mockOverview.mockImplementation(async (_, params) => ({
            ...EXAMPLE_PROMPT_SET_OVERVIEW,
            engine: params?.engine ?? null,
            topic: params?.topic ?? null,
        }))
        logic = contentAutopilotPromptsOverviewLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        const tabBefore = contentAutopilotLogic.values.workspaceTab
        logic.actions.selectOverviewTopic('Session replay')
        await expectLogic(logic).toDispatchActions(['setTopic', 'loadPromptSetOverviewSuccess']).toFinishAllListeners()

        expect(contentAutopilotLogic.values.workspaceTab).toEqual(tabBefore)
        expect(mockOverview).toHaveBeenLastCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            date_from: '-30d',
            branded: 'non_branded',
            topic: 'Session replay',
        })
        await expectLogic(contentAutopilotPromptsLogic).toFinishAllListeners()
        expect(jest.mocked(aeoPromptsList)).toHaveBeenLastCalledWith(
            String(MOCK_DEFAULT_TEAM.id),
            expect.objectContaining({ topic: 'Session replay' })
        )

        logic.actions.selectOverviewTopic('session Replay')
        await expectLogic(logic).toDispatchActions(['setTopic', 'loadPromptSetOverviewSuccess']).toFinishAllListeners()

        expect(mockOverview).toHaveBeenLastCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            date_from: '-30d',
            branded: 'non_branded',
        })
    })

    it('sends the date range and engine to the overview and the tiles', async () => {
        mockOverview.mockImplementation(async (_, params) => ({
            ...EXAMPLE_PROMPT_SET_OVERVIEW,
            engine: params?.engine ?? null,
            topic: params?.topic ?? null,
        }))
        logic = contentAutopilotPromptsOverviewLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        contentAutopilotFiltersLogic.actions.setDates('2026-10-01', '2026-10-07', 'overview')
        contentAutopilotFiltersLogic.actions.setEngine('claude-web-search', 'overview')
        await expectLogic(logic).toFinishAllListeners()

        expect(mockOverview).toHaveBeenLastCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            date_from: '2026-10-01',
            date_to: '2026-10-07',
            branded: 'non_branded',
            engine: 'claude-web-search',
        })
        for (const source of [logic.values.visibilityQuery?.source, logic.values.sourcesQuery?.source]) {
            expect((source as HogQLQuery).query).toContain('engine = {engine}')
            expect((source as HogQLQuery).query).not.toContain('prompt_topic')
            expect((source as HogQLQuery).values).toMatchObject({ engine: 'claude-web-search' })
        }
    })

    it('opens a prompt picked from the searches on the prompts tab', async () => {
        jest.mocked(aeoPromptsRetrieve).mockResolvedValue(EXAMPLE_PROMPTS[1])
        logic = contentAutopilotPromptsOverviewLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.openOverviewSearchPrompt(EXAMPLE_PROMPTS[1].id)
        await expectLogic(logic).toDispatchActions(['setWorkspaceTab', 'openPromptDetail'])
        expect(contentAutopilotLogic.values.workspaceTab).toEqual('prompts')
        expect(contentAutopilotPromptDetailLogic.values.promptId).toEqual(EXAMPLE_PROMPTS[1].id)
    })

    it('reloads the overview after a prompt is turned off', async () => {
        jest.mocked(aeoPromptsPartialUpdate).mockResolvedValue({ ...EXAMPLE_PROMPTS[0], active: false })
        logic = contentAutopilotPromptsOverviewLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(mockOverview).toHaveBeenCalledTimes(1)

        contentAutopilotPromptsLogic.actions.setPromptActive(EXAMPLE_PROMPTS[0].id, false)
        await expectLogic(logic).toDispatchActions(['setPromptActiveSuccess', 'loadPromptSetOverviewSuccess'])
        expect(mockOverview).toHaveBeenCalledTimes(2)
    })
})
