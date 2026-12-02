import { MOCK_DEFAULT_ORGANIZATION_MEMBER } from 'lib/api.mock'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { useState } from 'react'

import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { fullNameOrEmail } from 'lib/utils/strings'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { ErrorTrackingAlertRecipientSelection } from './errorTrackingAlertDestinations'
import { ErrorTrackingAlertRecipientSelect } from './ErrorTrackingAlertRecipientSelect'

const ROLE_ID = '0192a5b0-0000-7000-8000-000000000001'

function RecipientSelection(): JSX.Element {
    const [value, setValue] = useState<ErrorTrackingAlertRecipientSelection>({ userIds: [], roleIds: [] })
    return (
        <>
            <ErrorTrackingAlertRecipientSelect value={value} onChange={setValue} />
            <output data-testid="selection">{JSON.stringify(value)}</output>
        </>
    )
}

describe('ErrorTrackingAlertRecipientSelect', () => {
    beforeEach(() => {
        useMocks({
            get: {
                '/api/organizations/:organization_id/members/': {
                    results: [MOCK_DEFAULT_ORGANIZATION_MEMBER],
                },
                '/api/organizations/:organization_id/roles/': {
                    count: 1,
                    next: null,
                    previous: null,
                    results: [{ id: ROLE_ID, name: 'On-call', members: [] }],
                },
            },
        })
        initKeaTests()
    })

    afterEach(cleanup)

    it.each([false, true])('selects members and roles in the same field on quill=%s', async (quill) => {
        render(
            <Provider>
                <QuillSurfaceContext.Provider value={quill}>
                    <RecipientSelection />
                </QuillSurfaceContext.Provider>
            </Provider>
        )
        const input = screen.getByPlaceholderText('Search for members or roles')
        const user = MOCK_DEFAULT_ORGANIZATION_MEMBER.user
        fireEvent.click(input)
        fireEvent.click(await screen.findByText(fullNameOrEmail(user)))
        fireEvent.click(input)
        fireEvent.change(input, { target: { value: 'On-call' } })
        fireEvent.click(await screen.findByText('On-call (role)'))

        expect(JSON.parse(screen.getByTestId('selection').textContent ?? '{}')).toEqual({
            userIds: [user.id],
            roleIds: [ROLE_ID],
        })
    })
})
