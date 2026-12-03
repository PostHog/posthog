import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { ApiError } from 'lib/api-error'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { initKeaTests } from '~/test/init'

import {
    aeoBrandsList,
    aeoBrandsPartialUpdate,
    aeoPromptsBulkImport,
    aeoPromptsBulkSetTopic,
    aeoPromptsList,
    aeoPromptsPartialUpdate,
    aeoPromptsRankings,
    aeoPromptsTopics,
    aeoSetupContext,
} from '../generated/api'
import type { AEOBrandApi, AEOPromptApi, AEOSetupContextApi } from '../generated/api.schemas'
import { aiVisibilityBrandsLogic } from './aiVisibilityBrandsLogic'
import { contentAutopilotFiltersLogic } from './contentAutopilotFiltersLogic'
import { contentAutopilotLogic } from './contentAutopilotLogic'
import { PROMPTS_PAGE_SIZE, contentAutopilotPromptsLogic } from './contentAutopilotPromptsLogic'
import { EXAMPLE_PROMPT_SET_RANKINGS, EXAMPLE_PROMPT_TOPICS, EXAMPLE_PROMPTS } from './contentAutopilotStoryFixtures'

jest.mock('../generated/api', () => ({
    aeoBrandsList: jest.fn(),
    aeoBrandsPartialUpdate: jest.fn(),
    aeoPromptsList: jest.fn(),
    aeoPromptsTopics: jest.fn(),
    aeoPromptsPartialUpdate: jest.fn(),
    aeoPromptsBulkImport: jest.fn(),
    aeoPromptsBulkSetTopic: jest.fn(),
    aeoPromptsRankings: jest.fn(),
    aeoSetupContext: jest.fn(),
}))

jest.mock('lib/lemon-ui/LemonToast/LemonToast', () => ({ lemonToast: { error: jest.fn(), success: jest.fn() } }))

const mockPromptsList = jest.mocked(aeoPromptsList)
const mockPromptsTopics = jest.mocked(aeoPromptsTopics)
const mockPromptsPartialUpdate = jest.mocked(aeoPromptsPartialUpdate)
const mockPromptsBulkImport = jest.mocked(aeoPromptsBulkImport)
const mockPromptsBulkSetTopic = jest.mocked(aeoPromptsBulkSetTopic)
const mockSetupContext = jest.mocked(aeoSetupContext)
const mockPromptsRankings = jest.mocked(aeoPromptsRankings)

const setupContext = (activePrompts: number, maxActivePrompts: number): AEOSetupContextApi => ({
    websites: [],
    own_domains: ['hedgebox.net'],
    active_prompts: activePrompts,
    max_active_prompts: maxActivePrompts,
    paused_prompts: 0,
    keywords: 0,
    has_checks: true,
    ai_data_processing_approved: true,
    first_run_available: true,
    prompt_target: 20,
    prompt_count_max: 50,
    website_days: 7,
    first_run_checks: [],
    engines: [],
})

describe('contentAutopilotPromptsLogic', () => {
    let logic: ReturnType<typeof contentAutopilotPromptsLogic.build>

    beforeEach(() => {
        jest.clearAllMocks()
        // The branded segment persists in local storage, so a choice made in one test must not leak into the next.
        localStorage.clear()
        initKeaTests()
        mockPromptsList.mockResolvedValue({ count: 120, next: null, previous: null, results: EXAMPLE_PROMPTS })
        mockPromptsTopics.mockResolvedValue(EXAMPLE_PROMPT_TOPICS)
        mockSetupContext.mockResolvedValue(setupContext(3, 100))
        mockPromptsRankings.mockResolvedValue(EXAMPLE_PROMPT_SET_RANKINGS)
        jest.mocked(aeoBrandsList).mockResolvedValue({ count: 0, next: null, previous: null, results: [] })
    })

    afterEach(() => {
        logic?.unmount()
    })

    it('resets to the first page and sends the filters when a shared filter, archived or a list filter changes', async () => {
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        contentAutopilotLogic.actions.setWorkspaceTab('prompts')
        await expectLogic(logic).toFinishAllListeners()
        const filters = contentAutopilotFiltersLogic
        const base = { limit: PROMPTS_PAGE_SIZE, date_from: '-30d', include_brand_coverage: true }

        logic.actions.setPromptsPage(3)
        await expectLogic(logic).toFinishAllListeners()
        expect(mockPromptsList).toHaveBeenLastCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            ...base,
            offset: 2 * PROMPTS_PAGE_SIZE,
            branded: false,
        })

        filters.actions.setTopic('', 'prompts')
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ promptsPage: 1 })
        expect(mockPromptsList).toHaveBeenLastCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            ...base,
            offset: 0,
            topic: '',
            branded: false,
        })

        logic.actions.setPromptsPage(2)
        logic.actions.setShowArchived(true)
        filters.actions.setBrandedSegment('all', 'prompts')
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ promptsPage: 1 })
        expect(mockPromptsList).toHaveBeenLastCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            ...base,
            offset: 0,
            topic: '',
            include_archived: true,
        })

        // The window and the engine narrow the answers each row's brands and relevancy read, with or without a filter.
        filters.actions.setDates('-7d', null, 'prompts')
        filters.actions.setEngine('exa-answer', 'prompts')
        await expectLogic(logic).toFinishAllListeners()
        expect(mockPromptsList).toHaveBeenLastCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            ...base,
            offset: 0,
            topic: '',
            include_archived: true,
            date_from: '-7d',
            engine: 'exa-answer',
        })

        logic.actions.setPromptsPage(2)
        logic.actions.setNeedsImprovement(true)
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ promptsPage: 1, promptEngines: ['exa-answer'] })
        expect(mockPromptsList).toHaveBeenLastCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            ...base,
            offset: 0,
            topic: '',
            include_archived: true,
            needs_improvement: true,
            date_from: '-7d',
            engine: 'exa-answer',
        })

        logic.actions.setPromptsPage(2)
        logic.actions.setCoverage('competitors_only')
        logic.actions.setPromptsPage(2)
        logic.actions.setBrandFilter('rival.example.org')
        logic.actions.setExcludeOwnBrand(true)
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ promptsPage: 1 })
        expect(mockPromptsList).toHaveBeenLastCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            ...base,
            offset: 0,
            topic: '',
            include_archived: true,
            needs_improvement: true,
            date_from: '-7d',
            engine: 'exa-answer',
            coverage: 'competitors_only',
            brand: 'rival.example.org',
            exclude_own_brand: true,
        })
    })

    it('drops a filter on the own brand when it is excluded while the rankings reload', async () => {
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        logic.actions.loadBrandRankings()
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setBrandFilter('example.com', true)
        // A date change drops the rankings until the brand menu opens again.
        contentAutopilotFiltersLogic.actions.setDates('-7d', null, 'prompts')
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ brandRankings: null })

        logic.actions.setExcludeOwnBrand(true)
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ brandFilter: null })
        expect(mockPromptsList).toHaveBeenLastCalledWith(
            String(MOCK_DEFAULT_TEAM.id),
            expect.objectContaining({ brand: undefined, exclude_own_brand: true })
        )
    })

    it('offers the ranked brands to filter on, and drops a filter on the own brand once it is excluded', async () => {
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        // Most surfaces that mount the list never open the brand menu, so the rankings wait until it opens.
        expect(mockPromptsRankings).not.toHaveBeenCalled()

        logic.actions.loadBrandRankings()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.brandOptions.map((option) => [option.domain, option.isOwn])).toEqual([
            ['example.com', true],
            ['flagship.example.io', false],
            ['metrics.example.net', false],
            ['rival.example.org', false],
        ])

        logic.actions.setBrandFilter('example.com')
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setExcludeOwnBrand(true)
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ brandFilter: null })
        expect(logic.values.brandOptions.map((option) => option.domain)).not.toContain('example.com')
        expect(mockPromptsList).toHaveBeenLastCalledWith(
            String(MOCK_DEFAULT_TEAM.id),
            expect.objectContaining({ brand: undefined, exclude_own_brand: true })
        )

        // A competitor filter stays, because it is still one of the options.
        logic.actions.setBrandFilter('rival.example.org')
        logic.actions.setExcludeOwnBrand(false)
        logic.actions.setExcludeOwnBrand(true)
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ brandFilter: 'rival.example.org' })

        // A filter change can rank other competitors, so the menu reads them again with the new filters.
        logic.actions.loadBrandRankings()
        await expectLogic(logic).toFinishAllListeners()
        expect(mockPromptsRankings).toHaveBeenCalledTimes(1)
        contentAutopilotFiltersLogic.actions.setEngine('exa-answer', 'prompts')
        logic.actions.loadBrandRankings()
        await expectLogic(logic).toFinishAllListeners()
        expect(mockPromptsRankings).toHaveBeenLastCalledWith(
            String(MOCK_DEFAULT_TEAM.id),
            expect.objectContaining({ engine: 'exa-answer' })
        )
        expect(mockPromptsRankings).toHaveBeenCalledTimes(2)
    })

    it('reads the brands of each row only on the Prompts tab, and once when the tab opens', async () => {
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(mockPromptsList).toHaveBeenLastCalledWith(
            String(MOCK_DEFAULT_TEAM.id),
            expect.objectContaining({ include_brand_coverage: undefined })
        )
        mockPromptsList.mockClear()

        contentAutopilotLogic.actions.setWorkspaceTab('prompts')
        await expectLogic(logic).toFinishAllListeners()
        contentAutopilotLogic.actions.setWorkspaceTab('rankings')
        contentAutopilotLogic.actions.setWorkspaceTab('prompts')
        await expectLogic(logic).toFinishAllListeners()

        expect(mockPromptsList).toHaveBeenCalledTimes(1)
        expect(mockPromptsList).toHaveBeenLastCalledWith(
            String(MOCK_DEFAULT_TEAM.id),
            expect.objectContaining({ include_brand_coverage: true })
        )
    })

    it.each([
        [
            'the Prompts tab opens during a read from another tab',
            () => {
                contentAutopilotLogic.actions.setWorkspaceTab('rankings')
                contentAutopilotFiltersLogic.actions.setEngine('exa-answer', 'rankings')
                contentAutopilotLogic.actions.setWorkspaceTab('prompts')
            },
            () => {},
        ],
        [
            'the brand catalog changes during a read from the Prompts tab',
            () => {
                contentAutopilotFiltersLogic.actions.setEngine('exa-answer', 'prompts')
                contentAutopilotLogic.actions.setWorkspaceTab('rankings')
                logic.actions.brandCatalogChanged()
            },
            () => contentAutopilotLogic.actions.setWorkspaceTab('prompts'),
        ],
    ])('reads the brands again on the Prompts tab when %s', async (_, beforeResponse, afterResponse) => {
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        contentAutopilotLogic.actions.setWorkspaceTab('prompts')
        await expectLogic(logic).toFinishAllListeners()
        const settlers: (() => void)[] = []
        mockPromptsList.mockImplementation(
            () =>
                new Promise((resolve) =>
                    settlers.push(() => resolve({ count: 1, next: null, previous: null, results: EXAMPLE_PROMPTS }))
                )
        )
        mockPromptsList.mockClear()

        beforeResponse()
        settlers.forEach((settle) => settle())
        await expectLogic(logic).toFinishAllListeners()
        mockPromptsList.mockResolvedValue({ count: 1, next: null, previous: null, results: EXAMPLE_PROMPTS })
        afterResponse()
        await expectLogic(logic).toFinishAllListeners()

        expect(mockPromptsList).toHaveBeenCalledTimes(2)
        expect(mockPromptsList).toHaveBeenLastCalledWith(
            String(MOCK_DEFAULT_TEAM.id),
            expect.objectContaining({ include_brand_coverage: true })
        )
    })

    it('reads the competitors and the rows again after a brand catalog change', async () => {
        aiVisibilityBrandsLogic.mount()
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        contentAutopilotLogic.actions.setWorkspaceTab('prompts')
        logic.actions.loadBrandRankings()
        await expectLogic(logic).toFinishAllListeners()
        mockPromptsList.mockClear()

        jest.mocked(aeoBrandsPartialUpdate).mockResolvedValue({ id: 'brand-1' } as AEOBrandApi)
        aiVisibilityBrandsLogic.actions.updateBrand('brand-1', { kind: 'competitor', status: 'confirmed' })
        await expectLogic(aiVisibilityBrandsLogic).toFinishAllListeners()
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ brandRankings: null })
        expect(mockPromptsList).toHaveBeenCalledTimes(1)

        logic.actions.loadBrandRankings()
        await expectLogic(logic).toFinishAllListeners()
        expect(mockPromptsRankings).toHaveBeenCalledTimes(2)
        aiVisibilityBrandsLogic.unmount()
    })

    it('keeps the brand options of the newest filters when they change during a read', async () => {
        const settlers: (() => void)[] = []
        mockPromptsRankings.mockImplementation(
            (_, params) =>
                new Promise((resolve) =>
                    settlers.push(() =>
                        resolve({
                            ...EXAMPLE_PROMPT_SET_RANKINGS,
                            brands: EXAMPLE_PROMPT_SET_RANKINGS.brands.filter(
                                (brand) => !params?.engine || brand.is_target
                            ),
                        })
                    )
                )
        )
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.loadBrandRankings()
        contentAutopilotFiltersLogic.actions.setEngine('exa-answer', 'prompts')
        expect(settlers).toHaveLength(2)
        settlers[1]()
        settlers[0]()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.brandOptions.map((option) => option.domain)).toEqual(['example.com'])
    })

    it.each([
        ['the filter menu', false, 'pricing', 'competitors_only'],
        ['the filter menu, the topic and the coverage', true, null, null],
    ])('clears %s with one reload', async (_, includeTopic, topic, coverage) => {
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        contentAutopilotFiltersLogic.actions.setTopic('pricing', 'prompts')
        logic.actions.setNeedsImprovement(true)
        logic.actions.setShowArchived(true)
        logic.actions.setCoverage('competitors_only')
        logic.actions.setBrandFilter('rival.example.org')
        logic.actions.setExcludeOwnBrand(true)
        await expectLogic(logic).toFinishAllListeners()
        mockPromptsList.mockClear()

        logic.actions.clearListFilters(includeTopic)
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({
                needsImprovement: false,
                showArchived: false,
                coverage,
                brandFilter: null,
                excludeOwnBrand: false,
                filters: expect.objectContaining({ topic }),
            })
        expect(mockPromptsList).toHaveBeenCalledTimes(1)
    })

    it.each([
        ['ranks a competitor', EXAMPLE_PROMPT_SET_RANKINGS.brands, true],
        ['ranks only the own brand', EXAMPLE_PROMPT_SET_RANKINGS.brands.filter((brand) => brand.is_target), false],
    ])('tells an empty only-competitors list whether the project %s', async (_, brands, tracksCompetitors) => {
        mockPromptsRankings.mockResolvedValue({ ...EXAMPLE_PROMPT_SET_RANKINGS, brands })
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        mockPromptsList.mockResolvedValue({ count: 0, next: null, previous: null, results: [] })
        logic.actions.setCoverage('competitors_only')
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ tracksCompetitors })
    })

    it.each([
        ['forbidden', new ApiError('This feature is not available.', 403)],
        ['failed', new ApiError('Server error', 500)],
    ])('reports a %s error when the prompts fail to load', async (expected, error) => {
        mockPromptsList.mockRejectedValue(error)
        silenceKeaLoadersErrors()
        try {
            logic = contentAutopilotPromptsLogic()
            logic.mount()
            await expectLogic(logic).toFinishAllListeners().toMatchValues({ promptsError: expected, prompts: null })
        } finally {
            resumeKeaLoadersErrors()
        }
    })

    it('drops a stale prompts failure after a newer request resolved', async () => {
        const settlers: { resolve: () => void; reject: () => void }[] = []
        mockPromptsList.mockImplementation(
            () =>
                new Promise((resolve, reject) => {
                    settlers.push({
                        resolve: () => resolve({ count: 1, next: null, previous: null, results: [EXAMPLE_PROMPTS[0]] }),
                        reject: () => reject(new ApiError('Server error', 500)),
                    })
                })
        )
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        contentAutopilotFiltersLogic.actions.setTopic('pricing', 'prompts')
        await expectLogic(logic).toDispatchActions(['loadAeoPrompts', 'loadAeoPrompts'])
        expect(settlers).toHaveLength(2)

        settlers[1].resolve()
        await expectLogic(logic).toDispatchActions(['loadAeoPromptsSuccess'])
        settlers[0].reject()
        await expectLogic(logic)
            .toFinishAllListeners()
            .toNotHaveDispatchedActions(['loadAeoPromptsFailure'])
            .toMatchValues({ promptsError: null, prompts: expect.objectContaining({ count: 1 }) })
    })

    it.each([
        ['saves', true, false],
        ['rolls back', false, true],
    ])('turns a prompt off optimistically, then %s', async (_name, succeeds, expectedActive) => {
        const prompt = EXAMPLE_PROMPTS[0]
        let settle: () => void = () => {}
        mockPromptsPartialUpdate.mockReturnValue(
            new Promise<AEOPromptApi>((resolve, reject) => {
                settle = () => (succeeds ? resolve({ ...prompt, active: false }) : reject(new Error('Server error')))
            })
        )
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.setPromptActive(prompt.id, false)
        expect(logic.values.prompts?.results[0].active).toBe(false)
        expect(logic.values.promptActiveUpdating).toEqual({ [prompt.id]: true })

        settle()
        await expectLogic(logic).toFinishAllListeners()
        expect(mockPromptsPartialUpdate).toHaveBeenCalledWith(String(MOCK_DEFAULT_TEAM.id), prompt.id, {
            active: false,
        })
        expect(logic.values.prompts?.results[0].active).toBe(expectedActive)
        expect(logic.values.promptActiveUpdating).toEqual({})
        expect(lemonToast.error).toHaveBeenCalledTimes(succeeds ? 0 : 1)
    })

    it.each([
        ['closes the dialog and reloads the list', true],
        ['keeps the dialog open and shows why', false],
    ])('sends one prompt per unique line, then %s', async (_name, succeeds) => {
        if (succeeds) {
            mockPromptsBulkImport.mockResolvedValue({ created: 2, updated: 0, skipped: 0 })
        } else {
            mockPromptsBulkImport.mockRejectedValue(
                new ApiError('Bad request', 400, undefined, { detail: 'Prompt is too long' })
            )
        }
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        mockPromptsList.mockClear()

        logic.actions.openAddPrompts()
        logic.actions.addPrompts(
            '  Best session replay tool?\n\nbest session replay tool?\nHow do I track signups?  ',
            ' Replay '
        )
        await expectLogic(logic).toFinishAllListeners()

        expect(mockPromptsBulkImport).toHaveBeenCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            prompts: [
                { prompt: 'Best session replay tool?', topic: 'Replay' },
                { prompt: 'How do I track signups?', topic: 'Replay' },
            ],
        })
        expect(logic.values).toMatchObject({ addPromptsOpen: !succeeds, addPromptsSubmitting: false })
        expect(mockPromptsList).toHaveBeenCalledTimes(succeeds ? 1 : 0)
        expect(jest.mocked(lemonToast.error).mock.calls.map(([message]) => message)).toEqual(
            succeeds ? [] : ['Prompt is too long']
        )
    })

    it('reads the prompt limit, shows why a refused toggle failed, and reloads the count after a change', async () => {
        const prompt = EXAMPLE_PROMPTS.find((example) => !example.active) as AEOPromptApi
        const activeOf = (): boolean | undefined =>
            logic.values.prompts?.results.find((row) => row.id === prompt.id)?.active
        mockSetupContext.mockResolvedValue(setupContext(100, 100))
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ setupContext: setupContext(100, 100), promptLimitReached: true })

        const limitMessage =
            "You're tracking 100 prompts, and this project can track up to 100. Turn off some prompts first."
        mockPromptsPartialUpdate.mockRejectedValueOnce(
            new ApiError('Bad request', 400, undefined, { detail: limitMessage })
        )
        logic.actions.setPromptActive(prompt.id, true)
        await expectLogic(logic).toFinishAllListeners()
        expect(activeOf()).toBe(false)
        expect(lemonToast.error).toHaveBeenCalledWith(limitMessage)

        mockSetupContext.mockResolvedValue(setupContext(101, 150))
        mockPromptsPartialUpdate.mockResolvedValueOnce({ ...prompt, active: true })
        logic.actions.setPromptActive(prompt.id, true)
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ setupContext: setupContext(101, 150), promptLimitReached: false })
        expect(activeOf()).toBe(true)
    })

    it('keeps a row picked during a page load only when the page that arrives shows it', async () => {
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        const current = EXAMPLE_PROMPTS.filter((prompt) => !prompt.archived_at).map((prompt) => prompt.id)
        let resolvePage: (value: Awaited<ReturnType<typeof aeoPromptsList>>) => void = () => {}
        mockPromptsList.mockImplementationOnce(() => new Promise((resolve) => (resolvePage = resolve)))

        logic.actions.setPromptsPage(2)
        // The previous rows still show while the next page loads, so they can be picked.
        logic.actions.selectPrompts(current.slice(0, 2))
        const nextPage = EXAMPLE_PROMPTS.filter((prompt) => prompt.id !== current[0])
        resolvePage({ count: 120, next: null, previous: null, results: nextPage })
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.selectedPromptIds).toEqual([current[1]])
    })

    it.each([
        ['closes the dialog and reloads the list and the topics', true],
        ['keeps the dialog open and shows why', false],
    ])('sets the topic of the picked prompts, then %s', async (_name, succeeds) => {
        if (succeeds) {
            mockPromptsBulkSetTopic.mockResolvedValue({ prompts: 2, checks: 0 })
        } else {
            mockPromptsBulkSetTopic.mockRejectedValue(
                new ApiError('Bad request', 400, undefined, { detail: 'Restore archived prompts first.' })
            )
        }
        logic = contentAutopilotPromptsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        // Archived prompts accept no edit, so picking the whole page leaves them out.
        const current = EXAMPLE_PROMPTS.filter((prompt) => !prompt.archived_at).map((prompt) => prompt.id)
        expect(logic.values.selectablePromptIds).toEqual(current)
        logic.actions.selectPrompts(logic.values.selectablePromptIds)
        logic.actions.togglePromptSelected(current[0])
        mockPromptsList.mockClear()
        mockPromptsTopics.mockClear()

        logic.actions.openSetTopic()
        logic.actions.setPromptsTopic('Pricing')
        await expectLogic(logic).toFinishAllListeners()

        expect(mockPromptsBulkSetTopic).toHaveBeenCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            prompt_ids: current.slice(1),
            topic: 'Pricing',
        })
        expect(logic.values).toMatchObject({
            setTopicOpen: !succeeds,
            setTopicSaving: false,
            selectedPromptIds: succeeds ? [] : current.slice(1),
        })
        expect(mockPromptsList).toHaveBeenCalledTimes(succeeds ? 1 : 0)
        expect(mockPromptsTopics).toHaveBeenCalledTimes(succeeds ? 1 : 0)
        expect(jest.mocked(lemonToast.error).mock.calls.map(([message]) => message)).toEqual(
            succeeds ? [] : ['Restore archived prompts first.']
        )
    })
})
