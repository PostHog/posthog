import { FileSystemEntry } from '~/queries/schema/schema-general'

import { partitionShortcuts, pinShortcutId } from './sidebarPinsLogic'

describe('sidebarPinsLogic', () => {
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

    it('splits shortcuts into starred products and pinned records, each exactly once', () => {
        const shortcuts: FileSystemEntry[] = [
            { id: 'pin', path: 'Launch notes', type: 'notebook', ref: 'n', href: '/notebooks/n' },
            { id: 'person', path: 'Ada', type: 'person', href: '/person/ada' },
            // A record that shares a product's name and type links below the product's page, so it stays a pin.
            { id: 'same-name', path: 'Notebooks', type: 'notebook', href: '/notebooks/same-name' },
            // A star saved before its product's URL moved still matches by name.
            { id: 'moved-star', path: 'Notebooks', type: 'notebook', href: '/old-notebooks' },
            // Its type passes every pane's type filter, but it is the Notebooks product, starred from the Products pane.
            { id: 'star', path: 'Notebooks', type: 'notebook', href: '/notebooks' },
            // The backend stars a product with the `product` type and no link, so it matches by name.
            { id: 'backend-star', path: 'Session replay', type: 'product' },
            { id: 'patterns-star', path: 'Clusters', type: 'product' },
        ]
        const { starred, pinned } = partitionShortcuts(shortcuts)
        expect({ starred: starred.map((s) => s.id), pinned: pinned.map((s) => s.id) }).toEqual({
            starred: ['moved-star', 'star', 'backend-star', 'patterns-star'],
            pinned: ['pin', 'person', 'same-name'],
        })
    })
})
