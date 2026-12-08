import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from '@posthog/quill-primitives'

import { PageHeaderAction } from './page-header'

describe('PageHeader', () => {
    afterEach(cleanup)

    it('opens a menu from a tab action that is the menu trigger', async () => {
        render(
            <DropdownMenu>
                <DropdownMenuTrigger render={<PageHeaderAction label="Filters" />} />
                <DropdownMenuContent>
                    <DropdownMenuItem>By date</DropdownMenuItem>
                </DropdownMenuContent>
            </DropdownMenu>
        )

        await act(async () => {
            fireEvent.click(screen.getByText('Filters'))
        })

        expect(await screen.findByText('By date')).toBeTruthy()
    })
})
