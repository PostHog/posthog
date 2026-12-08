import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'

import { Button } from '@posthog/quill-primitives'

import {
    SearchableMenubar,
    SearchableMenubarCheckboxItem,
    SearchableMenubarItem,
    SearchableMenubarMenu,
    SearchableMenubarRadioGroup,
    SearchableMenubarRadioItem,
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

type LockKind = 'item' | 'checkbox' | 'radio'

function LockMenu({ kind, onRun }: { kind: LockKind; onRun: () => void }): React.ReactElement {
    const reason = 'Only owners can lock it'
    return (
        <SearchableMenubar>
            <SearchableMenubarMenu label="File">
                <SearchableMenubarItem>Export</SearchableMenubarItem>
                {/* eslint-disable-next-line react/forbid-elements -- quill has no router, so a link item renders a plain anchor */}
                <SearchableMenubarItem render={<a href="/insights" />}>Open insights</SearchableMenubarItem>
                {/* eslint-disable-next-line react/forbid-elements -- quill has no router, so a link item renders a plain anchor */}
                <SearchableMenubarItem render={<Button size="row" left render={<a href="/alerts" />} />}>
                    Open alerts
                </SearchableMenubarItem>
            </SearchableMenubarMenu>
            <SearchableMenubarMenu label="Edit">
                {kind === 'item' && (
                    <SearchableMenubarItem disabledReason={reason} onClick={onRun}>
                        Lock
                    </SearchableMenubarItem>
                )}
                {kind === 'checkbox' && (
                    <SearchableMenubarCheckboxItem checked={false} disabledReason={reason} onCheckedChange={onRun}>
                        Lock
                    </SearchableMenubarCheckboxItem>
                )}
                {kind === 'radio' && (
                    <SearchableMenubarRadioGroup value="open" onValueChange={onRun}>
                        <SearchableMenubarRadioItem value="locked" disabledReason={reason}>
                            Lock
                        </SearchableMenubarRadioItem>
                    </SearchableMenubarRadioGroup>
                )}
            </SearchableMenubarMenu>
        </SearchableMenubar>
    )
}

async function searchFromFile(query: string): Promise<void> {
    const fileTrigger = await screen.findByText('File')
    await act(async () => {
        fireEvent.click(fileTrigger)
    })
    const input = await screen.findByLabelText('Search all menus')
    await act(async () => {
        fireEvent.change(input, { target: { value: query } })
    })
}

describe('SearchableMenubar', () => {
    afterEach(cleanup)

    it.each([
        { from: false, to: true, stop: 'Menu' },
        { from: true, to: false, stop: 'File' },
    ])('moves the tab stop to $stop when the bar changes its fold', async ({ from, to, stop }) => {
        const bar = (folded: boolean): React.ReactElement => (
            <SearchableMenubar folded={folded}>
                <SearchableMenubarMenu label="File">
                    <SearchableMenubarItem>Export</SearchableMenubarItem>
                </SearchableMenubarMenu>
                <SearchableMenubarMenu label="Edit">
                    <SearchableMenubarItem>Rename</SearchableMenubarItem>
                </SearchableMenubarMenu>
            </SearchableMenubar>
        )
        const { container, rerender } = render(bar(from))
        await act(async () => {})
        await act(async () => {
            rerender(bar(to))
        })

        const stops = container.querySelectorAll('[data-slot=searchable-menubar] [tabindex="0"]')
        expect([...stops].map((element) => element.textContent)).toEqual([stop])
    })

    it('finds an item of a closed menu and toggles it from the search result', async () => {
        render(<LegendToggle />)

        await searchFromFile('legend')
        const result = await screen.findByText('Show legend')
        expect(screen.queryByText('Export')).toBeNull()
        await act(async () => {
            fireEvent.click(result)
        })

        expect(await screen.findByText('Legend shown')).toBeTruthy()
    })

    it.each<LockKind>(['item', 'checkbox', 'radio'])(
        'does not run a disabled %s from its search result',
        async (kind) => {
            const onRun = jest.fn()
            render(<LockMenu kind={kind} onRun={onRun} />)

            await searchFromFile('lock')
            const result = await screen.findByText('Lock')
            await act(async () => {
                fireEvent.click(result)
            })

            expect(onRun).not.toHaveBeenCalled()
        }
    )

    it.each([
        { query: 'export', label: 'Export', tag: 'BUTTON', href: null, type: 'button' },
        { query: 'insights', label: 'Open insights', tag: 'A', href: '/insights', type: null },
        { query: 'alerts', label: 'Open alerts', tag: 'A', href: '/alerts', type: null },
    ])('keeps the $label search result a menu row', async ({ query, label, tag, href, type }) => {
        render(<LockMenu kind="item" onRun={() => {}} />)

        await searchFromFile(query)
        const result = (await screen.findByText(label)).closest('[role=menuitem]')

        // The row's Button marks the element it renders with its size, so a result without it has lost the row's look.
        expect(result?.tagName).toBe(tag)
        expect(result?.getAttribute('data-size')).toBe('row')
        expect(result?.getAttribute('href')).toBe(href)
        // type="button" on a link means Base UI handled it as a native button, which a link is not.
        expect(result?.getAttribute('type')).toBe(type)
    })
})
