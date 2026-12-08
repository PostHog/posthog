import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import { AiVisibilityBrandNameInput } from './AiVisibilityBrandNameInput'

describe('AiVisibilityBrandNameInput', () => {
    afterEach(() => {
        cleanup()
    })

    it('saves once while the rename is pending, then shows the saved name when the rename is refused', () => {
        const onRename = jest.fn()
        const props = { name: 'Datadoghq', domain: 'datadoghq.com', onRename }
        const { rerender } = render(<AiVisibilityBrandNameInput {...props} />)
        const input = screen.getByLabelText('Name of datadoghq.com') as HTMLInputElement

        fireEvent.change(input, { target: { value: 'Datadog' } })
        fireEvent.blur(input)
        rerender(<AiVisibilityBrandNameInput {...props} disabledReason="Saving…" />)
        fireEvent.focus(input)
        fireEvent.blur(input)
        expect(onRename.mock.calls).toEqual([['Datadog']])

        rerender(<AiVisibilityBrandNameInput {...props} />)
        expect(input.value).toBe('Datadoghq')
    })
})
