import type { Meta, StoryObj } from '@storybook/react'
import { useState } from 'react'

import {
    SearchableMenubar,
    SearchableMenubarCheckboxItem,
    SearchableMenubarItem,
    SearchableMenubarMenu,
    SearchableMenubarRadioGroup,
    SearchableMenubarRadioItem,
    SearchableMenubarSeparator,
    SearchableMenubarSub,
} from './searchable-menubar'

const meta: Meta<typeof SearchableMenubar> = {
    title: 'Components/SearchableMenubar',
    component: SearchableMenubar,
    tags: ['autodocs'],
}

export default meta
type Story = StoryObj<typeof meta>

function Menus(): React.ReactElement {
    const [pinned, setPinned] = useState(false)
    const [density, setDensity] = useState('comfortable')
    return (
        <>
            <SearchableMenubarMenu label="File">
                <SearchableMenubarSub label="Create">
                    <SearchableMenubarItem>Dashboard</SearchableMenubarItem>
                    <SearchableMenubarItem>Insight</SearchableMenubarItem>
                </SearchableMenubarSub>
                <SearchableMenubarSeparator />
                <SearchableMenubarItem>Duplicate</SearchableMenubarItem>
                <SearchableMenubarSub label="Export">
                    <SearchableMenubarItem>PNG</SearchableMenubarItem>
                    <SearchableMenubarItem>CSV</SearchableMenubarItem>
                </SearchableMenubarSub>
                <SearchableMenubarSeparator />
                <SearchableMenubarItem variant="destructive">Delete dashboard</SearchableMenubarItem>
            </SearchableMenubarMenu>
            <SearchableMenubarMenu label="Edit">
                <SearchableMenubarItem>Rename</SearchableMenubarItem>
                <SearchableMenubarItem disabledReason="Only the owner can move this dashboard">
                    Move to folder
                </SearchableMenubarItem>
                <SearchableMenubarSeparator />
                <SearchableMenubarCheckboxItem checked={pinned} onCheckedChange={setPinned}>
                    Pinned
                </SearchableMenubarCheckboxItem>
            </SearchableMenubarMenu>
            <SearchableMenubarMenu label="View">
                <SearchableMenubarRadioGroup value={density} onValueChange={setDensity}>
                    <SearchableMenubarRadioItem value="comfortable">Comfortable</SearchableMenubarRadioItem>
                    <SearchableMenubarRadioItem value="compact">Compact</SearchableMenubarRadioItem>
                </SearchableMenubarRadioGroup>
            </SearchableMenubarMenu>
        </>
    )
}

/** Open any menu and type: the results come from every menu, with the current menu first. */
export const Default: Story = {
    render: () => (
        <SearchableMenubar>
            <Menus />
        </SearchableMenubar>
    ),
}

/** `folded` puts every menu in one "Menu", for a narrow row. Its search still reaches every item. */
export const Folded: Story = {
    render: () => (
        <SearchableMenubar folded>
            <Menus />
        </SearchableMenubar>
    ),
}
