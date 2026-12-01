import { expectLogic } from 'kea-test-utils'

import { initKeaTests } from '~/test/init'

import { aeoKeywordsCreate, aeoKeywordsList, aeoPromptsList } from '../generated/api'
import type { AEOKeywordApi, AEOPromptApi } from '../generated/api.schemas'
import { aiVisibilitySetupReviewLogic } from './aiVisibilitySetupReviewLogic'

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

    it('adds typed keywords in the form the API stores them, once each, next to the ones setup picked', async () => {
        const keyword = (id: string, text: string): AEOKeywordApi => ({ id, keyword: text }) as AEOKeywordApi
        jest.mocked(aeoPromptsList).mockResolvedValue({
            count: 0,
            next: null,
            previous: null,
            results: [],
        } as Awaited<ReturnType<typeof aeoPromptsList>>)
        jest.mocked(aeoKeywordsList).mockResolvedValue([keyword('k1', 'scheduling')])
        const logic = aiVisibilitySetupReviewLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadKeywordsSuccess'])

        jest.mocked(aeoKeywordsList).mockResolvedValue([keyword('k1', 'scheduling'), keyword('k2', 'dental software')])
        await expectLogic(logic, () => logic.actions.addKeywords('Dental   Software, scheduling')).toDispatchActions([
            'addKeywordsDone',
            'loadKeywordsSuccess',
        ])

        expect(aeoKeywordsCreate).toHaveBeenCalledWith(expect.any(String), {
            keywords: ['dental software', 'scheduling'],
        })
        expect(logic.values.keywordRows).toEqual([
            { keyword: 'scheduling', id: 'k1' },
            { keyword: 'dental software', id: 'k2' },
        ])
        expect(logic.values.keywordsUpdating).toEqual({})
        logic.unmount()
    })
})
