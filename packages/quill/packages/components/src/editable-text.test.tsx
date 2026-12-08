import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

import { EditableText } from './editable-text'

describe('EditableText', () => {
    afterEach(cleanup)

    it.each(['Enter', 'Escape'])('puts focus back on the name after %s closes the field', async (key) => {
        render(<EditableText aria-label="Name" value="Revenue" onSave={jest.fn()} />)
        await act(async () => {
            fireEvent.click(screen.getByText('Revenue'))
        })

        const field = screen.getByLabelText('Name')
        await act(async () => {
            fireEvent.keyDown(field, { key })
        })

        expect(document.activeElement).toBe(screen.getByText('Revenue').closest('button'))
    })

    it('keeps the name a heading while it is edited', async () => {
        render(<EditableText aria-label="Name" value="Revenue" onSave={jest.fn()} render={<h1 />} />)
        await act(async () => {
            fireEvent.click(screen.getByText('Revenue'))
        })

        expect(screen.getByLabelText('Name').closest('h1')).toBeTruthy()
    })
})
