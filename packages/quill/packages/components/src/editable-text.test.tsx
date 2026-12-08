import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'

import { Dialog, DialogContent, DialogTitle } from '@posthog/quill-primitives'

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

    it('closes only the field when Escape is pressed in a dialog', async () => {
        render(
            <Dialog defaultOpen>
                <DialogContent>
                    <DialogTitle>Dashboard</DialogTitle>
                    <EditableText aria-label="Name" value="Revenue" onSave={jest.fn()} />
                </DialogContent>
            </Dialog>
        )
        await act(async () => {
            fireEvent.click(screen.getByText('Revenue'))
        })
        await act(async () => {
            fireEvent.keyDown(screen.getByLabelText('Name'), { key: 'Escape' })
        })

        expect(screen.queryByLabelText('Name')).toBeNull()
        expect(screen.getByText('Dashboard')).toBeTruthy()
    })

    it('does not save on the Enter that confirms an IME conversion', async () => {
        const onSave = jest.fn()
        render(<EditableText aria-label="Name" value="Revenue" onSave={onSave} />)
        await act(async () => {
            fireEvent.click(screen.getByText('Revenue'))
        })
        const field = screen.getByLabelText('Name')
        await act(async () => {
            fireEvent.change(field, { target: { value: 'にほん' } })
            fireEvent.keyDown(field, { key: 'Enter', keyCode: 229 })
        })

        expect(onSave).not.toHaveBeenCalled()
        expect(screen.getByLabelText('Name')).toBeTruthy()
    })

    it('describes the name as editable without reading the hint as part of the heading', () => {
        render(<EditableText aria-label="Name" value="Revenue" onSave={jest.fn()} render={<h1 />} />)

        // nosemgrep: jest-no-byrole-name-queries -- the computed name is the contract under test, on a few elements
        expect(screen.getByRole('heading', { name: 'Revenue' })).toBeTruthy()
        // nosemgrep: jest-no-byrole-name-queries -- the computed name is the contract under test, on a few elements
        expect(screen.getByRole('button', { name: 'Revenue', description: 'Edit Name' })).toBeTruthy()
    })

    it('keeps the name a heading while it is edited', async () => {
        render(<EditableText aria-label="Name" value="Revenue" onSave={jest.fn()} render={<h1 />} />)
        await act(async () => {
            fireEvent.click(screen.getByText('Revenue'))
        })

        expect(screen.getByLabelText('Name').closest('h1')).toBeTruthy()
    })
})
