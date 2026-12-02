import { fireEvent, render, screen, within } from '@testing-library/react'

import { PropertyFilterPicker } from './PropertyFilterPicker'

it('lists same-name event and person properties under their own sections and picks from the selected type', async () => {
    const onPick = jest.fn()
    render(
        <PropertyFilterPicker
            filters={[]}
            onPick={onPick}
            onClose={jest.fn()}
            search={{
                label: 'More properties',
                load: async () => [
                    { key: 'plan', label: 'Plan', source: 'event' },
                    { key: 'plan', label: 'Plan', source: 'person' },
                ],
            }}
        />
    )

    const search = screen.getByPlaceholderText('Search properties')
    fireEvent.change(search, { target: { value: 'Plan' } })
    const events = await screen.findByRole('group', { name: 'Event properties' })
    expect(within(events).getByText('Plan')).toBeTruthy()
    expect(within(screen.getByRole('group', { name: 'Person properties' })).getByText('Plan')).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Person' }))
    expect((search as HTMLInputElement).value).toBe('Plan')
    expect(screen.queryByRole('group', { name: 'Event properties' })).toBeNull()
    fireEvent.keyDown(search, { key: 'Enter' })

    expect(onPick).toHaveBeenCalledWith({ type: 'property', label: 'Plan', config: { key: 'plan', source: 'person' } })
})
