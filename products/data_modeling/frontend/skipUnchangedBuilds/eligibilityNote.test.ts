import { ApiError } from 'lib/api'

import { canCheckAgain, eligibilityNote, failureOf } from './eligibilityNote'

describe('eligibilityNote', () => {
    it.each([
        ['checking', null, true, null, 'checking', false],
        ['the caller cannot read what the view reads', null, false, 'denied', 'denied', false],
        ['the query does not run', null, false, 'query', 'failed', true],
        ['the check failed for another reason', null, false, 'other', 'failed', true],
        [
            'a model that cannot skip',
            { eligible: false, reason: 'reads events', warnings: [] },
            false,
            null,
            'ineligible',
            true,
        ],
        [
            'a model that can skip with a warning',
            { eligible: true, reason: null, warnings: ['W'] },
            false,
            null,
            'warning',
            false,
        ],
        ['a model that can skip', { eligible: true, reason: null, warnings: [] }, false, null, null, false],
    ] as const)('%s', (_name, eligibility, loading, failure, kind, checkAgain) => {
        const note = eligibilityNote(
            eligibility ? { ...eligibility, warnings: [...eligibility.warnings] } : null,
            loading,
            failure
        )
        expect([note?.kind ?? null, canCheckAgain(note)]).toEqual([kind, checkAgain])
    })

    it('names the reason a model rebuilds without saying it never skips', () => {
        expect(eligibilityNote({ eligible: false, reason: 'reads events', warnings: [] }, false, null)?.text).toEqual(
            'Scheduled runs rebuild this model for now, even with this on. Reason: Reads events.'
        )
    })

    it.each([
        [403, 'denied'],
        [400, 'query'],
        [500, 'other'],
    ] as const)('reads a %s as %s', (status, failure) => {
        expect(failureOf(new ApiError('failed', status))).toEqual(failure)
    })
})
