import { MOCK_TEAM_ID } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { BindLogic } from 'kea'

import { recordRequests, useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { CheckEditorModal } from './CheckEditorModal'
import { ChecksTable } from './ChecksTable'
import { dataQualityCheckEditorLogic } from './dataQualityCheckEditorLogic'
import { dataQualityChecksLogic } from './dataQualityChecksLogic'
import { CheckTypeEnumApi, type DataQualityCheckApi } from './generated/api.schemas'

jest.mock('scenes/data-management/database/databaseTableListLogic', () => ({
    databaseTableListLogic: { loadDatabase: jest.fn(() => ({ type: 'load database (mock)' })) },
}))

const PROPS = { subjectType: 'view' as const, subjectId: 'view-1' }

const CHECK = {
    id: 'check-1',
    name: 'orders_customer_id_not_null',
    check_type: CheckTypeEnumApi.NotNull,
    column_name: 'customer_id',
    enabled: true,
    severity: 'error',
    description: '',
    last_status: 'pass',
    last_run_at: '2024-01-01T00:00:00Z',
    config: {},
    tags: [],
} as unknown as DataQualityCheckApi

describe('CheckEditorModal', () => {
    afterEach(cleanup)

    beforeEach(() => {
        useMocks({
            get: {
                '/api/projects/:team_id/data_quality_checks/': { results: [CHECK] },
                '/api/projects/:team_id/data_quality_checks/health/': [],
                '/api/projects/:team_id/data_quality_checks/check_types/': [
                    {
                        check_type: CheckTypeEnumApi.NotNull,
                        description: 'No value in the column is null.',
                        requires_column: true,
                        config_schema: {},
                    },
                ],
                '/api/projects/:team_id/data_quality_runs/': { results: [] },
            },
        })
        initKeaTests()
    })

    function renderChecks(): void {
        dataQualityChecksLogic(PROPS).mount()
        render(
            <BindLogic logic={dataQualityCheckEditorLogic} props={{ surface: 'test' }}>
                <ChecksTable {...PROPS} columns={['customer_id']} outputSchema={[]} />
                <CheckEditorModal />
            </BindLogic>
        )
    }

    async function openRowMenuItem(label: string): Promise<void> {
        fireEvent.click(await screen.findByLabelText(`Actions for check ${CHECK.name}`))
        fireEvent.click(await screen.findByText(label))
    }

    it('patches the description edited in the modal onto the existing check', async () => {
        const update = recordRequests([200, { ...CHECK, description: 'Every order keeps a customer' }])
        useMocks({ patch: { '/api/projects/:team_id/data_quality_checks/:id/': update.handler } })
        renderChecks()

        await openRowMenuItem('Edit')
        const modal = (await screen.findByText('Edit check')).closest<HTMLElement>('.LemonModal')!
        fireEvent.change(within(modal).getByPlaceholderText('Every order has to belong to a customer'), {
            target: { value: 'Every order keeps a customer' },
        })
        const save = modal.querySelector('[data-attr="data-quality-check-save"]')!
        await waitFor(() => expect(save).toHaveAttribute('aria-disabled', 'false'))
        fireEvent.click(save)

        await waitFor(() =>
            expect(update.requests).toEqual([
                {
                    method: 'PATCH',
                    path: `/api/projects/${MOCK_TEAM_ID}/data_quality_checks/${CHECK.id}/`,
                    body: expect.objectContaining({ description: 'Every order keeps a customer' }),
                },
            ])
        )
    })

    it('deletes a check from its row menu after confirmation', async () => {
        const deletion = recordRequests([204])
        useMocks({ delete: { '/api/projects/:team_id/data_quality_checks/:id/': deletion.handler } })
        renderChecks()

        await openRowMenuItem('Delete')
        const dialog = (await screen.findByText('Delete this check?')).closest<HTMLElement>('.LemonModal')!
        fireEvent.click(within(dialog).getByText('Delete'))

        await waitFor(() =>
            expect(deletion.requests).toEqual([
                {
                    method: 'DELETE',
                    path: `/api/projects/${MOCK_TEAM_ID}/data_quality_checks/${CHECK.id}/`,
                    body: null,
                },
            ])
        )
    })
})
