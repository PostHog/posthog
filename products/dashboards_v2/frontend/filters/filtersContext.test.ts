import { validFilterValues, withLockedValues } from './filtersContext'
import { TIME_FILTER_SPEC } from './time/timeFilterSpec'

describe('validFilterValues', () => {
    it('drops a value its filter type rejects, such as a hand-edited URL range, and keeps the rest', () => {
        const saved = [
            { id: 'time', type: 'time', config: {} },
            { id: 'other', type: 'unknown', config: {} },
        ]
        const values = { time: { from: 'yesterday', to: 'now' }, other: 'kept' }

        expect(validFilterValues(values, saved, [TIME_FILTER_SPEC])).toEqual({ other: 'kept' })
    })
})

describe('withLockedValues', () => {
    const saved = [{ id: 'browser', type: 'select', config: {}, locked: true, value: ['Chrome'] }]

    it.each([
        { name: 'a viewer gets the locked value over their own', canEdit: false, expected: ['Chrome'] },
        { name: 'an editor keeps their own pick to try before locking it', canEdit: true, expected: ['Safari'] },
    ])('$name', ({ canEdit, expected }) => {
        expect(withLockedValues({ browser: ['Safari'] }, saved, canEdit).browser).toEqual(expected)
    })
})
