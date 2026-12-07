import { fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'

import type { OptionEditorProps, OptionValue } from '../vizTypes'
import { ChartOptionCustom } from './ChartOptionCustom'

function DraftForm({ value, onChange }: OptionEditorProps<OptionValue>): JSX.Element {
    const [draft] = useState(String(value))
    return (
        <button type="button" onClick={() => onChange('typed')}>
            {draft}
        </button>
    )
}

describe('ChartOptionCustom', () => {
    it('restarts the form when the option changes from outside it, and not when the form saved it', () => {
        const onChange = jest.fn()
        const { rerender } = render(<ChartOptionCustom Editor={DraftForm} value="first" onChange={onChange} />)
        fireEvent.click(screen.getByText('first'))
        rerender(<ChartOptionCustom Editor={DraftForm} value="typed" onChange={onChange} />)
        expect(screen.queryByText('first')).not.toBeNull()

        rerender(<ChartOptionCustom Editor={DraftForm} value="undone" onChange={onChange} />)
        expect(screen.queryByText('undone')).not.toBeNull()
    })
})
