import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import type { ScopePickerGroup } from 'lib/scopes'

import { ScopeAccessGroup } from './ScopeAccessGroup'

const group: ScopePickerGroup = {
    label: 'Feature flags',
    rows: [
        {
            key: 'feature_flag',
            label: 'Feature flag',
            value: 'write',
            warning: 'Can change what people see.',
            disabledReasons: { none: 'This app requires this permission.' },
        },
    ],
}

describe('ScopeAccessGroup', () => {
    afterEach(() => {
        cleanup()
    })

    // A closed group shows the lock marker first, then the warning marker, right after its toggle
    it.each([
        ['lock', 0, "Some of these permissions can't be removed"],
        ['warning', 1, 'Some of these permissions have a warning'],
    ])('opens the %s marker tooltip on click', async (_name, markerIndex, text) => {
        render(<ScopeAccessGroup group={group} onChangeRow={jest.fn()} onChangeGroup={jest.fn()} dataAttrPrefix="t" />)

        const markers = screen
            .getByText('Feature flags')
            .closest('button')!
            .parentElement!.querySelectorAll(':scope > svg')
        fireEvent.click(markers[markerIndex])

        expect(await screen.findByText(text)).toBeTruthy()
    })
})
