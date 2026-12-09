import type { AEOSetupStepApi } from 'products/web_analytics/frontend/generated/api.schemas'

import { stepRow } from './AiVisibilitySetupChecklist'

describe('stepRow', () => {
    test.each([
        ['', 'Added 20'],
        ['fewer', 'Added 12 of 20'],
        ['prompt_limit', 'Added 20. Some are paused because the project reached its limit of active prompts'],
    ])('a done prompts step with detail %p notes %p', (detail, note) => {
        const added = detail === 'fewer' ? 12 : 20
        const step = { step: 'prompts', status: 'done', added, requested: 20, detail } as AEOSetupStepApi
        expect(stepRow(step).note).toEqual(note)
    })
})
