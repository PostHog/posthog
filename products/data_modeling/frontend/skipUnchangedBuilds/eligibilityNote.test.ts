import { eligibilityNote } from './eligibilityNote'

describe('eligibilityNote', () => {
    it.each([
        ['checking', null, true, false, 'checking'],
        ['the check failed', null, false, true, 'failed'],
        [
            'a model that cannot skip',
            { eligible: false, reason: 'reads events', warnings: [] },
            false,
            false,
            'ineligible',
        ],
        [
            'a model that can skip with a warning',
            { eligible: true, reason: null, warnings: ['W'] },
            false,
            false,
            'warning',
        ],
        ['a model that can skip', { eligible: true, reason: null, warnings: [] }, false, false, null],
    ])('%s', (_name, eligibility, loading, failed, kind) => {
        expect(eligibilityNote(eligibility, loading, failed)?.kind ?? null).toEqual(kind)
    })

    it('names the reason a model rebuilds without saying it never skips', () => {
        expect(eligibilityNote({ eligible: false, reason: 'reads events', warnings: [] }, false, false)?.text).toEqual(
            'Scheduled runs rebuild this model for now, even with this on. Reason: Reads events.'
        )
    })
})
