import { MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { Provider } from 'kea'

import { recordRequests, useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { NotebooksTable } from './NotebooksTable'

const NOTEBOOK = {
    id: 'notebook-id',
    short_id: 'nb-123',
    title: 'Weekly review',
    is_template: false,
    deleted: false,
    created_at: '2025-01-01T00:00:00Z',
    created_by: null,
    last_modified_at: '2025-01-01T00:00:00Z',
    last_modified_by: null,
}

describe('NotebooksTable', () => {
    afterEach(() => {
        cleanup()
    })

    it('soft-deletes a notebook from its row menu', async () => {
        const deletion = recordRequests([200, { ...NOTEBOOK, deleted: true }])
        useMocks({
            get: { '/api/projects/:team_id/notebooks/': { results: [NOTEBOOK], count: 1, next: null, previous: null } },
            patch: { '/api/projects/:team_id/notebooks/:short_id/': deletion.handler },
        })
        initKeaTests()
        render(
            <Provider>
                <NotebooksTable />
            </Provider>
        )

        const row = (await screen.findByText(NOTEBOOK.title)).closest('tr')!
        fireEvent.click(within(row).getByLabelText('more'))
        fireEvent.click(await screen.findByText('Delete'))

        await waitFor(() =>
            expect(deletion.requests).toEqual([
                {
                    method: 'PATCH',
                    path: `/api/projects/${MOCK_TEAM_ID}/notebooks/${NOTEBOOK.short_id}/`,
                    body: expect.objectContaining({ deleted: true }),
                },
            ])
        )
    })
})
