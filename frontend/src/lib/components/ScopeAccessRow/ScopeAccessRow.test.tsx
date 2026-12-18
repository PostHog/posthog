import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import type { ScopePickerRow } from 'lib/scopes'

import { ScopeAccessRow } from './ScopeAccessRow'

const INFO = 'Alerts on insights.'
const LOCK_REASON = 'This app requires this permission.'

const row: ScopePickerRow = {
    key: 'alert',
    label: 'Alert',
    value: 'write',
    info: INFO,
    disabledReasons: { none: LOCK_REASON },
}

describe('ScopeAccessRow', () => {
    afterEach(() => {
        cleanup()
    })

    // The lock icon renders before the info icon, both right after the label
    it.each([
        ['lock', 0, LOCK_REASON],
        ['info', 1, INFO],
    ])('opens the %s tooltip on click', async (_name, iconIndex, text) => {
        render(<ScopeAccessRow row={row} onChange={jest.fn()} />)

        const icons = screen.getByText('Alert').parentElement!.querySelectorAll('svg')
        fireEvent.click(icons[iconIndex])

        expect(await screen.findByText(text)).toBeTruthy()
    })
})
