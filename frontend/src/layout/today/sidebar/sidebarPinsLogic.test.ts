import { pinShortcutId } from './sidebarPinsLogic'

describe('pinShortcutId', () => {
    const ids = new Map([
        ['dashboard:/dashboard/7', 'sc-href'],
        ['insight:abc123', 'sc-ref'],
    ])

    test.each([
        { name: 'finds a pin keyed on its href', pin: { key: 'dashboard:/dashboard/7' }, id: 'sc-href' },
        {
            name: 'finds a pin keyed on its href whose shortcut stored only a ref',
            pin: { key: 'insight:/insights/abc123', type: 'insight/trends', ref: 'abc123' },
            id: 'sc-ref',
        },
        { name: 'finds nothing for a pin with no shortcut', pin: { key: 'notebook:/notebooks/x' }, id: undefined },
    ])('$name', ({ pin, id }) => {
        expect(pinShortcutId(pin, ids)).toBe(id)
    })
})
