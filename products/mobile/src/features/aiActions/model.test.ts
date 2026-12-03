import type { ReportTaskActionApi } from '@/api/reports'

import { MAX_SUGGESTED_PROMPTS, reportActionRequest, reportAiActions } from './model'

function item(overrides: Partial<ReportTaskActionApi>): ReportTaskActionApi {
    return {
        action: 'suggested_prompt',
        available: true,
        disabled_reason: null,
        suggested_prompt_index: null,
        text: 'Request',
        ...overrides,
    }
}

describe('reportAiActions', () => {
    test('keeps available pull request actions and suggested prompts in server order', () => {
        expect(
            reportAiActions([
                item({ action: 'get_it_merged', text: 'Merge it' }),
                item({ action: 'make_it_green', text: 'Fix CI' }),
                item({ action: 'suggested_prompt', suggested_prompt_index: 0, text: ' Who is affected? ' }),
            ])
        ).toEqual([
            { key: 'get_it_merged', kind: 'get_it_merged', label: 'Get it merged', text: 'Merge it' },
            { key: 'make_it_green', kind: 'make_it_green', label: 'Make it green', text: 'Fix CI' },
            {
                key: 'suggested_prompt:0',
                kind: 'suggested_prompt',
                label: 'Who is affected?',
                text: 'Who is affected?',
                suggestedPromptIndex: 0,
            },
        ])
    })

    test('leaves out unavailable actions, implement and ask', () => {
        expect(
            reportAiActions([
                item({ action: 'resolve_conflicts', available: false, disabled_reason: 'No conflicts.' }),
                item({ action: 'implement' }),
                item({ action: 'ask' }),
                item({ action: 'suggested_prompt', suggested_prompt_index: 0, available: false }),
            ])
        ).toEqual([])
    })

    test('drops prompts without an index or text and caps the rest', () => {
        const prompts = Array.from({ length: MAX_SUGGESTED_PROMPTS + 2 }, (_, index) =>
            item({ suggested_prompt_index: index, text: `Prompt ${index}` })
        )
        const actions = reportAiActions([
            item({ suggested_prompt_index: null, text: 'No index' }),
            item({ suggested_prompt_index: 9, text: '   ' }),
            ...prompts,
        ])
        expect(actions.map((action) => action.suggestedPromptIndex)).toEqual([0, 1, 2])
    })
})

test('preserves the PR action gate when editing and uses ask for an edited prompt', () => {
    const [merge, prompt] = reportAiActions([
        item({ action: 'get_it_merged', text: 'Merge it' }),
        item({ suggested_prompt_index: 2, text: 'Which browsers?' }),
    ])
    if (!merge || !prompt) throw new Error('Expected both fixture actions')
    expect(reportActionRequest(merge, 'Merge it')).toEqual({ action: 'get_it_merged' })
    expect(reportActionRequest(merge, ' Wait for review ')).toEqual({
        action: 'get_it_merged',
        message: 'Wait for review',
    })
    expect(reportActionRequest(prompt, 'Which browsers?')).toEqual({
        action: 'suggested_prompt',
        suggested_prompt_index: 2,
    })
    expect(reportActionRequest(prompt, 'Which versions?')).toEqual({ action: 'ask', message: 'Which versions?' })
})
