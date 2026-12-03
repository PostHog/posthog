import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { initKeaTests } from '~/test/init'

import { aeoPromptsCheckRetrieve, aeoPromptsCitations, aeoPromptsRetrieve } from '../generated/api'
import { type CitationsLookup, contentAutopilotCitationsModalLogic } from './contentAutopilotCitationsModalLogic'
import { contentAutopilotLogic } from './contentAutopilotLogic'
import { contentAutopilotPromptDetailLogic } from './contentAutopilotPromptDetailLogic'
import { EXAMPLE_FULL_CHECK, EXAMPLE_PROMPT_CITATIONS, EXAMPLE_PROMPTS } from './contentAutopilotStoryFixtures'

jest.mock('../generated/api', () => ({
    aeoPromptsCheckRetrieve: jest.fn(),
    aeoPromptsCitations: jest.fn(),
    aeoPromptsRetrieve: jest.fn(),
    aeoPromptsStats: jest.fn(),
    aeoPromptsChecks: jest.fn(),
}))

const mockCitations = jest.mocked(aeoPromptsCitations)
const mockCheckRetrieve = jest.mocked(aeoPromptsCheckRetrieve)

const page = (offset: number, limit: number): ReturnType<typeof aeoPromptsCitations> =>
    Promise.resolve({
        count: EXAMPLE_PROMPT_CITATIONS.length,
        next: null,
        previous: null,
        results: EXAMPLE_PROMPT_CITATIONS.slice(offset, offset + limit),
    })

const OWN_PAGE: CitationsLookup = {
    kind: 'url',
    value: 'https://example.com/docs/product-analytics',
    dateFrom: '2026-10-01',
    dateTo: '2026-10-30',
    branded: 'non_branded',
}

describe('contentAutopilotCitationsModalLogic', () => {
    let logic: ReturnType<typeof contentAutopilotCitationsModalLogic.build>

    beforeEach(() => {
        jest.clearAllMocks()
        initKeaTests()
        logic = contentAutopilotCitationsModalLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
    })

    it('loads the answers for the lookup in its filters, appends the next page and knows an own page', async () => {
        mockCitations.mockImplementation((_, params) => page(params?.offset ?? 0, 2))

        logic.actions.openCitations(
            { ...OWN_PAGE, engine: 'openai-web-search', topic: null, brandId: 'brand-1' },
            'rankings-pages'
        )
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ hasMoreCitations: true, isOwnPage: true })
        expect(mockCitations).toHaveBeenCalledWith(String(MOCK_DEFAULT_TEAM.id), {
            url: OWN_PAGE.value,
            date_from: '2026-10-01',
            date_to: '2026-10-30',
            branded: 'non_branded',
            engine: 'openai-web-search',
            brand: 'brand-1',
            limit: 10,
            offset: 0,
        })

        logic.actions.loadMoreCitations()
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ hasMoreCitations: false })
        expect(mockCitations).toHaveBeenLastCalledWith(
            String(MOCK_DEFAULT_TEAM.id),
            expect.objectContaining({ offset: 2, engine: 'openai-web-search' })
        )
        expect(logic.values.citations?.results.map((citation) => citation.id)).toEqual(
            EXAMPLE_PROMPT_CITATIONS.map((citation) => citation.id)
        )
    })

    it('reads the whole answer of an expanded row once, and only when the row is cut short', async () => {
        mockCitations.mockImplementation((_, params) => page(params?.offset ?? 0, 10))
        mockCheckRetrieve.mockResolvedValue(EXAMPLE_FULL_CHECK)
        logic.actions.openCitations(OWN_PAGE, 'rankings-pages')
        await expectLogic(logic).toFinishAllListeners()
        const [cutShort, whole] = EXAMPLE_PROMPT_CITATIONS

        logic.actions.expandCitation(cutShort)
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.expandCitation(cutShort)
        logic.actions.expandCitation(whole)
        await expectLogic(logic).toFinishAllListeners()

        expect(mockCheckRetrieve.mock.calls).toEqual([[String(MOCK_DEFAULT_TEAM.id), cutShort.prompt_id, cutShort.id]])
        expect(logic.values.fullAnswers).toEqual({ [cutShort.id]: EXAMPLE_FULL_CHECK.answer_text })
    })

    it('keeps the whole answer of every row expanded while another one loads', async () => {
        mockCitations.mockImplementation((_, params) => page(params?.offset ?? 0, 10))
        const first = EXAMPLE_PROMPT_CITATIONS[0]
        const second = { ...first, id: '00000000-0000-4000-8000-000000000405' }
        const resolvers: Record<string, () => void> = {}
        mockCheckRetrieve.mockImplementation(
            (_team, _prompt, checkId) =>
                new Promise((resolve) => {
                    resolvers[checkId] = () => resolve({ ...EXAMPLE_FULL_CHECK, id: checkId, answer_text: checkId })
                })
        )
        logic.actions.openCitations(OWN_PAGE, 'rankings-pages')
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.expandCitation(first)
        logic.actions.expandCitation(second)
        resolvers[first.id]()
        resolvers[second.id]()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.fullAnswers).toEqual({ [first.id]: first.id, [second.id]: second.id })
    })

    it('drops the previous lookup and ignores its late answer', async () => {
        let resolveFirst: (value: Awaited<ReturnType<typeof aeoPromptsCitations>>) => void = () => {}
        mockCitations
            .mockImplementationOnce(() => new Promise((resolve) => (resolveFirst = resolve)))
            .mockImplementationOnce(() => page(1, 1))

        logic.actions.openCitations(OWN_PAGE, 'rankings-pages')
        logic.actions.openCitations({ ...OWN_PAGE, kind: 'search', value: 'funnels' }, 'overview-searches')
        resolveFirst({ count: 3, next: null, previous: null, results: EXAMPLE_PROMPT_CITATIONS })
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.citations).toEqual({ count: 3, results: [EXAMPLE_PROMPT_CITATIONS[1]] })
        expect(logic.values.isOwnPage).toBe(false)
    })

    it.each([
        ['a report that marks the page as yours', true, true],
        ['the answers alone', undefined, false],
    ])('takes a page cited only with tracking parameters as yours from %s', async (_, isOwnPage, expected) => {
        const tracked = { ...EXAMPLE_PROMPT_CITATIONS[0], target_urls: [`${OWN_PAGE.value}?utm_source=openai`] }
        mockCitations.mockResolvedValue({ count: 1, next: null, previous: null, results: [tracked] })

        logic.actions.openCitations({ ...OWN_PAGE, isOwnPage }, 'rankings-pages')

        await expectLogic(logic).toFinishAllListeners().toMatchValues({ isOwnPage: expected })
    })

    it('closes and opens a prompt from the list on the prompts tab', async () => {
        mockCitations.mockImplementation(() => page(0, 10))
        jest.mocked(aeoPromptsRetrieve).mockResolvedValue(EXAMPLE_PROMPTS[1])
        logic.actions.openCitations(OWN_PAGE, 'rankings-pages')
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.openCitationPrompt(EXAMPLE_PROMPTS[1].id)

        await expectLogic(logic).toMatchValues({ lookup: null, citations: null })
        expect(contentAutopilotLogic.values.workspaceTab).toEqual('prompts')
        expect(contentAutopilotPromptDetailLogic.values.promptId).toEqual(EXAMPLE_PROMPTS[1].id)
    })
})
