import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

import { Button } from '@posthog/quill-primitives'

import { SwitcherMenu } from './switcher-menu'

describe('SwitcherMenu', () => {
    afterEach(cleanup)

    it('announces that nothing matches while the actions still show', async () => {
        render(
            <SwitcherMenu
                defaultOpen
                trigger={<Button>Switch dashboard</Button>}
                groups={[{ label: 'Dashboards', items: [{ value: 'revenue', label: 'Revenue' }] }]}
                actions={[{ value: 'new', label: 'New dashboard', onSelect: jest.fn() }]}
                onSelect={jest.fn()}
                emptyText="No dashboard matches"
            />
        )

        await act(async () => {
            fireEvent.change(screen.getByPlaceholderText('Search'), { target: { value: 'zzz' } })
        })

        const status = screen.getByText('No dashboard matches').closest('[role=status]')
        expect(status).toBeTruthy()
        // A listbox may hold only options and groups, so a status row inside it is skipped or misread.
        expect(status?.closest('[role=listbox]')).toBeNull()
        expect(screen.getByText('New dashboard')).toBeTruthy()
    })

    it('names the popup and list after the trigger, and the search after its placeholder', () => {
        render(
            <SwitcherMenu
                defaultOpen
                trigger={<Button aria-label="Switch dashboard" />}
                groups={[{ label: 'Dashboards', items: [{ value: 'revenue', label: 'Revenue' }] }]}
                onSelect={jest.fn()}
                searchPlaceholder="Search dashboards"
                emptyText="No dashboard matches"
            />
        )

        // nosemgrep: jest-no-byrole-name-queries -- the computed name is the contract under test, on a few elements
        expect(screen.getByRole('dialog', { name: 'Switch dashboard' })).toBeTruthy()
        // nosemgrep: jest-no-byrole-name-queries -- the computed name is the contract under test, on a few elements
        expect(screen.getByRole('listbox', { name: 'Switch dashboard' })).toBeTruthy()
        expect(screen.getByLabelText('Search dashboards').tagName).toBe('INPUT')
    })
})
