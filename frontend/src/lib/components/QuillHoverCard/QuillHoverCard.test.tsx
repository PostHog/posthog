import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent, { UserEvent } from '@testing-library/user-event'

import { QuillHoverCard } from './QuillHoverCard'

type Press = (user: UserEvent, trigger: HTMLElement) => Promise<void>

describe('QuillHoverCard', () => {
    afterEach(() => cleanup())

    it.each<[string, Press, boolean]>([
        ['stays closed on a mouse click', (user, trigger) => user.click(trigger), false],
        ['opens on a touch tap', (user, trigger) => user.pointer({ keys: '[TouchA]', target: trigger }), true],
        [
            'opens on a keyboard press that follows a mouse click',
            async (user, trigger) => {
                await user.click(trigger)
                // The pointer must leave, or the hover delay opens the card and hides a rejected press.
                await user.unhover(trigger)
                // Base UI turns Enter on the trigger into a click that has a detail of 0. jsdom does not run that
                // path, so the test sends the click.
                fireEvent.click(trigger, { detail: 0 })
            },
            true,
        ],
    ])('%s', async (_name, press, opens) => {
        const user = userEvent.setup()
        render(
            <QuillHoverCard content={<div>Card content</div>}>
                <span>5 minutes ago</span>
            </QuillHoverCard>
        )

        await press(user, screen.getByText('5 minutes ago'))

        await waitFor(() => expect(screen.queryByText('Card content') !== null).toBe(opens))
    })
})
