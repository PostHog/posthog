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
                emptyLabel="No dashboard matches"
            />
        )

        await act(async () => {
            fireEvent.change(screen.getByPlaceholderText('Search'), { target: { value: 'zzz' } })
        })

        expect(screen.getByText('No dashboard matches').closest('[role=status]')).toBeTruthy()
        expect(screen.getByText('New dashboard')).toBeTruthy()
    })
})
