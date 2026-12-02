import { fireEvent, render, screen } from '@testing-library/react'

import { PropertyFilterPicker } from './PropertyFilterPicker'

it('shows same-name event and person properties separately and picks from the selected type', async () => {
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
    await screen.findByRole('option', { name: /Plan.*Event property/ })
    expect(screen.getByRole('option', { name: /Plan.*Person property/ })).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Person properties' }))
    expect((search as HTMLInputElement).value).toBe('Plan')
    expect(screen.queryByRole('option', { name: /Plan.*Event property/ })).toBeNull()
    fireEvent.keyDown(search, { key: 'Enter' })

    expect(onPick).toHaveBeenCalledWith({ type: 'property', label: 'Plan', config: { key: 'plan', source: 'person' } })
})
