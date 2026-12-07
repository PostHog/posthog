import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

import {
    SearchableMenubar,
    SearchableMenubarCheckboxItem,
    SearchableMenubarItem,
    SearchableMenubarMenu,
} from './searchable-menubar'

describe('SearchableMenubar', () => {
    afterEach(cleanup)

    it('finds an item of a closed menu and toggles it from the search result', async () => {
        const onCheckedChange = jest.fn()
        render(
            <SearchableMenubar>
                <SearchableMenubarMenu label="File">
                    <SearchableMenubarItem>Export</SearchableMenubarItem>
                </SearchableMenubarMenu>
                <SearchableMenubarMenu label="View">
                    <SearchableMenubarCheckboxItem checked={false} onCheckedChange={onCheckedChange}>
                        Show legend
                    </SearchableMenubarCheckboxItem>
                </SearchableMenubarMenu>
            </SearchableMenubar>
        )

        const fileTrigger = await screen.findByText('File')
        await act(async () => {
            fireEvent.click(fileTrigger)
        })
        const input = await screen.findByLabelText('Search all menus')
        await act(async () => {
            fireEvent.change(input, { target: { value: 'legend' } })
        })
        const result = await screen.findByText('Show legend')
        expect(screen.queryByText('Export')).toBeNull()
        await act(async () => {
            fireEvent.click(result)
        })

        expect(onCheckedChange).toHaveBeenCalledWith(true)
    })
})
