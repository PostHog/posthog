import { cleanup, render, screen } from '@testing-library/react'

import { ContextMenu, ContextMenuCheckboxItem, ContextMenuContent, ContextMenuTrigger } from './context-menu'
import { DropdownMenu, DropdownMenuCheckboxItem, DropdownMenuContent, DropdownMenuTrigger } from './dropdown-menu'

describe('menu checkbox items', () => {
    afterEach(cleanup)

    // The row is the checkbox. A control inside it is a second, unnamed checkbox that a screen reader announces.
    it.each([
        [
            'DropdownMenu',
            <DropdownMenu open key="dropdown">
                <DropdownMenuTrigger>Open</DropdownMenuTrigger>
                <DropdownMenuContent>
                    <DropdownMenuCheckboxItem checked>Pinned</DropdownMenuCheckboxItem>
                    <DropdownMenuCheckboxItem checked={false}>Starred</DropdownMenuCheckboxItem>
                </DropdownMenuContent>
            </DropdownMenu>,
        ],
        [
            'ContextMenu',
            <ContextMenu open key="context">
                <ContextMenuTrigger>Open</ContextMenuTrigger>
                <ContextMenuContent>
                    <ContextMenuCheckboxItem checked>Pinned</ContextMenuCheckboxItem>
                    <ContextMenuCheckboxItem checked={false}>Starred</ContextMenuCheckboxItem>
                </ContextMenuContent>
            </ContextMenu>,
        ],
    ])('keeps every control out of a %s checkbox row', async (_, menu) => {
        render(menu)

        const rows = await screen.findAllByRole('menuitemcheckbox')
        expect(rows).toHaveLength(2)
        for (const row of rows) {
            expect(row.querySelector('[role=checkbox], [tabindex], button, input')).toBeNull()
        }
    })
})
