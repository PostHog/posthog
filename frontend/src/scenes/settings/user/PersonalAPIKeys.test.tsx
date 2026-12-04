import { MOCK_DEFAULT_USER } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { Provider } from 'kea'

import { userLogic } from 'scenes/userLogic'

import { themeLogic } from '~/layout/navigation-3000/themeLogic'
import { recordRequests, useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { PersonalAPIKeys } from './PersonalAPIKeys'

const EXISTING_KEY = {
    id: 'existing-key',
    label: 'Reports bot',
    scopes: ['*'],
    scoped_organizations: [],
    scoped_teams: [],
    created_at: '2024-01-01T00:00:00Z',
    last_used_at: null,
    expires_at: null,
}

describe('PersonalAPIKeys', () => {
    beforeEach(() => {
        initKeaTests()
        userLogic.mount()
        userLogic.actions.loadUserSuccess(MOCK_DEFAULT_USER)
        // The one-time key dialog renders a CodeSnippet, which reads themeLogic.
        themeLogic.mount()
    })

    afterEach(() => {
        cleanup()
    })

    function renderKeys(): void {
        render(
            <Provider>
                <PersonalAPIKeys />
            </Provider>
        )
    }

    it('creates an all-access key from the form', async () => {
        const create = recordRequests([201, { ...EXISTING_KEY, id: 'new-key', label: 'Zapier', value: 'phx_test' }])
        useMocks({
            get: { '/api/personal_api_keys/': [] },
            post: { '/api/personal_api_keys/': create.handler },
        })
        renderKeys()

        fireEvent.click(screen.getByText('Create personal API key'))
        const modal = document.querySelector<HTMLElement>('.LemonModal')!
        fireEvent.change(within(modal).getByPlaceholderText('For example "Reports bot" or "Zapier"'), {
            target: { value: 'Zapier' },
        })
        fireEvent.click(within(modal).getByText('All access'))
        fireEvent.click(within(modal).getByText('Select preset'))
        fireEvent.click(within(document.querySelector<HTMLElement>('.Popover__content')!).getByText('All access'))
        fireEvent.click(within(modal).getByText('Create key'))

        await waitFor(() =>
            expect(create.requests).toEqual([
                {
                    method: 'POST',
                    path: '/api/personal_api_keys/',
                    body: expect.objectContaining({ label: 'Zapier', access_type: 'all', scopes: ['*'] }),
                },
            ])
        )
    })

    it('deletes a key from its row menu after confirmation', async () => {
        const deletion = recordRequests([204])
        useMocks({
            get: { '/api/personal_api_keys/': [EXISTING_KEY] },
            delete: { '/api/personal_api_keys/:id/': deletion.handler },
        })
        renderKeys()

        const row = (await screen.findByText('Reports bot')).closest('tr')!
        fireEvent.click(within(row.querySelector<HTMLElement>('td:last-child')!).getByRole('button'))
        fireEvent.click(await screen.findByText('Delete'))
        fireEvent.click(await screen.findByText('Permanently delete'))

        await waitFor(() =>
            expect(deletion.requests).toEqual([
                { method: 'DELETE', path: '/api/personal_api_keys/existing-key/', body: null },
            ])
        )
    })
})
