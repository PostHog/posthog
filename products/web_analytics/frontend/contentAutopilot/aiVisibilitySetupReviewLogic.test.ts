import { expectLogic } from 'kea-test-utils'

import { initKeaTests } from '~/test/init'

import { aeoKeywordsCreate, aeoKeywordsList, aeoPromptsList } from '../generated/api'
import type { AEOEngineSettingApi, AEOKeywordApi, AEOPromptApi } from '../generated/api.schemas'
import { aiVisibilitySetupReviewLogic, reviewEngines } from './aiVisibilitySetupReviewLogic'

jest.mock('../generated/api', () => ({
    aeoPromptsList: jest.fn(),
    aeoKeywordsList: jest.fn(async () => []),
    aeoKeywordsCreate: jest.fn(async () => ({})),
    aeoSetupContext: jest.fn(() => new Promise(() => {})),
}))

describe('aiVisibilitySetupReviewLogic', () => {
    beforeEach(() => {
        jest.clearAllMocks()
        initKeaTests()
    })

    it.each([
        ['prompts', 'promptsFailed', 'loadPrompts'],
        ['keywords', 'keywordsFailed', 'loadKeywords'],
    ] as const)(
        'offers a retry when the %s fail to load, so the step leaves its skeleton',
        async (_name, flag, load) => {
            const list = load === 'loadPrompts' ? aeoPromptsList : aeoKeywordsList
            jest.mocked(aeoPromptsList).mockResolvedValue({
                count: 0,
                next: null,
                previous: null,
                results: [],
            } as Awaited<ReturnType<typeof aeoPromptsList>>)
            jest.mocked(list).mockRejectedValue(new Error('500'))
            const logic = aiVisibilitySetupReviewLogic()
            logic.mount()
            await expectLogic(logic).toDispatchActions([`${load}Failure`])
            expect(logic.values[flag]).toBe(true)

            if (load === 'loadPrompts') {
                jest.mocked(aeoPromptsList).mockResolvedValue({
                    count: 0,
                    next: null,
                    previous: null,
                    results: [],
                } as Awaited<ReturnType<typeof aeoPromptsList>>)
            } else {
                jest.mocked(aeoKeywordsList).mockResolvedValue([])
            }
            await expectLogic(logic, () => logic.actions[load]()).toDispatchActions([`${load}Success`])
            expect(logic.values[flag]).toBe(false)
            expect(logic.values.prompts ?? ([] as AEOPromptApi[])).toEqual([])
            logic.unmount()
        }
    )

    const keyword = (id: string, text: string): AEOKeywordApi => ({ id, keyword: text }) as AEOKeywordApi

    const mountWithKeywords = async (
        loaded: AEOKeywordApi[]
    ): Promise<ReturnType<typeof aiVisibilitySetupReviewLogic.build>> => {
        jest.mocked(aeoPromptsList).mockResolvedValue({
            count: 0,
            next: null,
            previous: null,
            results: [],
        } as Awaited<ReturnType<typeof aeoPromptsList>>)
        jest.mocked(aeoKeywordsList).mockResolvedValue(loaded)
        const logic = aiVisibilitySetupReviewLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadKeywordsSuccess'])
        return logic
    }

    it('adds only the typed keywords the list lacks, in the form the API stores them, and clears the draft', async () => {
        const logic = await mountWithKeywords([keyword('k1', 'scheduling')])
        jest.mocked(aeoKeywordsCreate).mockResolvedValue({ created: 1, skipped: 0 })
        jest.mocked(aeoKeywordsList).mockResolvedValue([keyword('k1', 'scheduling'), keyword('k2', 'dental software')])

        logic.actions.setKeywordDraft('Dental   Software, scheduling')
        // The new keyword has its id by the time it stops saving, so it never shows as off.
        await expectLogic(logic, () => logic.actions.addKeywords(logic.values.newDraftKeywords))
            .toDispatchActions(['addKeywordsDone'])
            .toMatchValues({
                keywordRows: [
                    { keyword: 'scheduling', id: 'k1' },
                    { keyword: 'dental software', id: 'k2' },
                ],
                keywordsUpdating: {},
                keywordDraft: '',
            })

        expect(aeoKeywordsCreate).toHaveBeenCalledWith(expect.any(String), { keywords: ['dental software'] })
        logic.unmount()
    })

    it('keeps text typed while a keyword saves, and holds the next add until it ends', async () => {
        const logic = await mountWithKeywords([keyword('k1', 'scheduling')])
        let finish = (): void => {}
        jest.mocked(aeoKeywordsCreate).mockImplementation(
            () => new Promise((resolve) => (finish = () => resolve({ created: 1, skipped: 0 })))
        )
        jest.mocked(aeoKeywordsList).mockResolvedValue([keyword('k1', 'scheduling'), keyword('k2', 'dental software')])

        logic.actions.setKeywordDraft('dental software')
        logic.actions.addKeywords(logic.values.newDraftKeywords)
        logic.actions.setKeywordDraft('billing')
        expect(logic.values.addKeywordsDisabledReason).toBe('Saving…')
        await expectLogic(logic, finish).toDispatchActions(['addKeywordsDone'])

        expect(logic.values.keywordDraft).toBe('billing')
        logic.unmount()
    })

    it('keeps a saved keyword saving when the reload fails, and ends the add once a retry loads its id', async () => {
        const logic = await mountWithKeywords([keyword('k1', 'scheduling')])
        jest.mocked(aeoKeywordsCreate).mockResolvedValue({ created: 1, skipped: 0 })
        jest.mocked(aeoKeywordsList).mockRejectedValue(new Error('500'))

        logic.actions.setKeywordDraft('dental software')
        await expectLogic(logic, () => logic.actions.addKeywords(logic.values.newDraftKeywords))
            .toDispatchActions(['loadKeywordsFailure'])
            .toMatchValues({
                keywordRows: [
                    { keyword: 'scheduling', id: 'k1' },
                    { keyword: 'dental software', id: null },
                ],
                keywordsUpdating: { 'dental software': true },
                keywordsFailed: true,
            })

        jest.mocked(aeoKeywordsList).mockResolvedValue([keyword('k1', 'scheduling'), keyword('k2', 'dental software')])
        await expectLogic(logic, () => logic.actions.loadKeywords())
            .toDispatchActions(['addKeywordsDone'])
            .toMatchValues({
                keywordRows: [
                    { keyword: 'scheduling', id: 'k1' },
                    { keyword: 'dental software', id: 'k2' },
                ],
                keywordsUpdating: {},
                keywordsFailed: false,
                keywordDraft: '',
            })
        logic.unmount()
    })

    it('ignores a reload that started before the add, so it cannot clear the new keyword id', async () => {
        const logic = await mountWithKeywords([keyword('k1', 'scheduling')])
        let finishStale = (): void => {}
        const stale = new Promise<AEOKeywordApi[]>(
            (resolve) => (finishStale = () => resolve([keyword('k1', 'scheduling')]))
        )
        jest.mocked(aeoKeywordsList).mockImplementationOnce(() => stale)
        logic.actions.loadKeywords()
        jest.mocked(aeoKeywordsCreate).mockResolvedValue({ created: 1, skipped: 0 })
        jest.mocked(aeoKeywordsList).mockResolvedValue([keyword('k1', 'scheduling'), keyword('k2', 'dental software')])

        logic.actions.setKeywordDraft('dental software')
        await expectLogic(logic, () => logic.actions.addKeywords(logic.values.newDraftKeywords)).toDispatchActions([
            'addKeywordsDone',
        ])
        finishStale()
        await stale
        // The loader picks the response up a few microtasks after it resolves.
        for (let tick = 0; tick < 5; tick++) {
            await Promise.resolve()
        }

        expect(logic.values.keywordRows).toEqual([
            { keyword: 'scheduling', id: 'k1' },
            { keyword: 'dental software', id: 'k2' },
        ])
        logic.unmount()
    })

    it.each([
        ['the request fails', () => jest.mocked(aeoKeywordsCreate).mockRejectedValue(new Error('500'))],
        [
            'the API skips the keyword',
            () => jest.mocked(aeoKeywordsCreate).mockResolvedValue({ created: 0, skipped: 1 }),
        ],
    ])('keeps the draft and drops the unsaved row when %s, so Add can retry it', async (_case, respond) => {
        const logic = await mountWithKeywords([keyword('k1', 'scheduling')])
        respond()

        logic.actions.setKeywordDraft('dental software')
        await expectLogic(logic, () => logic.actions.addKeywords(logic.values.newDraftKeywords)).toDispatchActions([
            'addKeywordsDone',
        ])

        expect(logic.values.keywordRows).toEqual([{ keyword: 'scheduling', id: 'k1' }])
        expect(logic.values.keywordDraft).toBe('dental software')
        expect(logic.values.addKeywordsDisabledReason).toBeUndefined()
        logic.unmount()
    })

    it.each([
        ['an empty draft', '', 'Type a keyword'],
        ['a keyword the list has', 'scheduling', 'Already in the list'],
        ['a keyword longer than the API stores', `dental ${'x'.repeat(100)}`, 'Keywords can be up to 100 characters'],
        ['a keyword at the length limit', 'x'.repeat(100), undefined],
        ['a keyword named like an object property', 'constructor', undefined],
        ['a keyword named like the prototype key', '__proto__', undefined],
    ])('gives %s the right reason not to add it', async (_case, draft, reason) => {
        const logic = await mountWithKeywords([keyword('k1', 'scheduling')])
        logic.actions.setKeywordDraft(draft)
        expect(logic.values.addKeywordsDisabledReason).toBe(reason)
        logic.unmount()
    })

    it.each([
        ['an engine setup offers, even when off', 'openai-web-search', false, true],
        ['another engine the project still runs', 'exa-answer', true, true],
        ['another engine that is off', 'exa-answer', false, false],
        ['another engine this deployment cannot run', 'perplexity-web-search', true, false],
    ])('lists %s', (_case, engine, enabled, listed) => {
        const setting = { engine, enabled, available: engine !== 'perplexity-web-search' } as AEOEngineSettingApi
        expect(reviewEngines([setting])).toEqual(listed ? [setting] : [])
    })
})
