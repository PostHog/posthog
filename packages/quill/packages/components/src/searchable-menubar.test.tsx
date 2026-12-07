import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'

import {
    SearchableMenubar,
    SearchableMenubarCheckboxItem,
    SearchableMenubarItem,
    SearchableMenubarMenu,
} from './searchable-menubar'

function LegendToggle(): React.ReactElement {
    const [legend, setLegend] = useState(false)
    return (
        <>
            <output>{legend ? 'Legend shown' : 'Legend hidden'}</output>
            <SearchableMenubar>
                <SearchableMenubarMenu label="File">
                    <SearchableMenubarItem>Export</SearchableMenubarItem>
                </SearchableMenubarMenu>
                <SearchableMenubarMenu label="View">
                    <SearchableMenubarCheckboxItem checked={legend} onCheckedChange={setLegend}>
                        Show legend
                    </SearchableMenubarCheckboxItem>
                </SearchableMenubarMenu>
            </SearchableMenubar>
        </>
    )
}

describe('SearchableMenubar', () => {
    afterEach(cleanup)

    it('finds an item of a closed menu and toggles it from the search result', async () => {
        render(<LegendToggle />)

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

        expect(await screen.findByText('Legend shown')).toBeTruthy()
    })
})
