import { fireEvent, render, screen } from '@testing-library/react'
import { createPortal } from 'react-dom'

import { Composer, ComposerContent, ComposerInput, ComposerToolbar } from './composer'

describe('Composer', () => {
    it('keeps focus in a popup portaled out of its toolbar', () => {
        render(
            <Composer>
                <ComposerInput>
                    <ComposerContent>
                        <textarea aria-label="Reply" data-slot="input-group-control" />
                    </ComposerContent>
                    <ComposerToolbar aria-label="Message actions">
                        {createPortal(<input aria-label="Search emoji" />, document.body)}
                    </ComposerToolbar>
                </ComposerInput>
            </Composer>
        )
        const search = screen.getByLabelText('Search emoji')

        search.focus()
        fireEvent.click(search)

        expect(document.activeElement).toBe(search)
    })
})
