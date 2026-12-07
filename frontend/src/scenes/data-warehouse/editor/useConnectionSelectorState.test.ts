import { MANAGED_TRINO_CONNECTION, isSelectedConnectionDisabled } from './useConnectionSelectorState'

describe('isSelectedConnectionDisabled', () => {
    const groups = [
        {
            options: [
                { value: 'ok', label: 'Ok' },
                { value: 'gone', label: 'Gone (unavailable)', disabled: true, disabledReason: 'Unavailable' },
            ],
        },
    ]

    it.each([
        { name: 'an available connection', value: 'ok', trinoReason: undefined, disabled: false },
        { name: 'an unavailable connection', value: 'gone', trinoReason: undefined, disabled: true },
        { name: 'Trino where it is enabled', value: MANAGED_TRINO_CONNECTION, trinoReason: undefined, disabled: false },
        { name: 'Trino where it is not enabled', value: MANAGED_TRINO_CONNECTION, trinoReason: 'Off', disabled: true },
    ])('flags $name: $disabled', ({ value, trinoReason, disabled }) => {
        expect(isSelectedConnectionDisabled(value, groups, trinoReason)).toBe(disabled)
    })
})
