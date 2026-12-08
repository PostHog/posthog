import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
    TabsTrigger,
} from '@posthog/quill-primitives'

import {
    PageHeader,
    PageHeaderAction,
    PageHeaderActions,
    PageHeaderTabActions,
    PageHeaderTabRow,
    PageHeaderTabs,
    PageHeaderTitleRow,
} from './page-header'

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

    // jsdom measures the header as 0px wide, so it renders folded and the tab actions sit in the ⋮ menu.
    it('keeps a disabled tab action disabled in the narrow menu', async () => {
        const onClick = jest.fn()
        render(
            <PageHeader>
                <PageHeaderTabRow>
                    <PageHeaderTabs aria-label="Dashboard sections" defaultValue="overview">
                        <TabsTrigger value="overview">Overview</TabsTrigger>
                    </PageHeaderTabs>
                    <PageHeaderTabActions>
                        <PageHeaderAction label="Delete" disabled onClick={onClick} />
                    </PageHeaderTabActions>
                </PageHeaderTabRow>
            </PageHeader>
        )

        // nosemgrep: jest-no-byrole-name-queries -- the computed name is the contract under test, on a few elements
        expect(screen.getByRole('tablist', { name: 'Dashboard sections' })).toBeTruthy()
        await act(async () => {
            fireEvent.click(screen.getByLabelText('More actions'))
        })
        await act(async () => {
            fireEvent.click(await screen.findByText('Delete'))
        })

        expect(onClick).not.toHaveBeenCalled()
    })

    it('folds actions grouped in a fragment one by one', async () => {
        render(
            <PageHeader>
                <PageHeaderTitleRow>
                    <PageHeaderActions>
                        <>
                            <Button>Test</Button>
                            <Button>Save</Button>
                        </>
                    </PageHeaderActions>
                </PageHeaderTitleRow>
                <PageHeaderTabRow>
                    <PageHeaderTabs aria-label="Sections" defaultValue="overview">
                        <TabsTrigger value="overview">Overview</TabsTrigger>
                    </PageHeaderTabs>
                    <PageHeaderTabActions>
                        <>
                            <PageHeaderAction label="Refresh" />
                        </>
                    </PageHeaderTabActions>
                </PageHeaderTabRow>
            </PageHeader>
        )

        expect(screen.queryByText('Test')).toBeNull()
        expect(screen.getByText('Save')).toBeTruthy()
        await act(async () => {
            fireEvent.click(screen.getByLabelText('More actions'))
        })
        expect(await screen.findByText('Refresh')).toBeTruthy()
    })
})
