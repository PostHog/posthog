import { validFilterValues, withDefaultValues, withLockedValues } from './filtersContext'
import { propertyFilterSpec } from './property/propertyFilterSpec'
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

    it('keeps a cleared cohort, so its default "in cohort" does not come back', () => {
        const saved = [{ id: 'cohort', type: 'property', config: { key: '12', source: 'cohort' } }]
        const kinds = [propertyFilterSpec([])]

        expect(withDefaultValues(validFilterValues({ cohort: [] }, saved, kinds), saved, kinds)).toEqual({ cohort: [] })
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
