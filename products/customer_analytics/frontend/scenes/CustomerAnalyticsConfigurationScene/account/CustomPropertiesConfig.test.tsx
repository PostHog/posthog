import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useActions, useValues } from 'kea'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonDialog } from 'lib/lemon-ui/LemonDialog'

import type { CustomPropertyDefinitionApi } from 'products/customer_analytics/frontend/generated/api.schemas'

import { CustomPropertiesConfig } from './CustomPropertiesConfig'
import { customPropertyDefinitionsLogic } from './customPropertyDefinitionsLogic'

jest.mock('kea', () => ({ ...jest.requireActual('kea'), useActions: jest.fn(), useValues: jest.fn() }))
jest.mock('lib/hooks/useFeatureFlag', () => ({ useFeatureFlag: jest.fn() }))
jest.mock('lib/lemon-ui/LemonDialog', () => ({ LemonDialog: { open: jest.fn() } }))
jest.mock('lib/components/RestrictedArea', () => ({
    RestrictionScope: { Project: 'project' },
    useRestrictedArea: jest.fn(() => null),
}))
jest.mock('./CustomPropertyModal', () => ({ CustomPropertyModal: () => null }))

describe('CustomPropertiesConfig', () => {
    const open = LemonDialog.open as jest.Mock
    const deleteDefinition = jest.fn()
    const longDescription = 'This custom property tracks the recurring revenue reported for the account. '
        .repeat(40)
        .trim()
    let description: string | null
    const propertyDefinition: CustomPropertyDefinitionApi = {
        id: 'definition-1',
        name: 'ARR',
        key: null,
        description: null,
        display_type: 'currency',
        is_big_number: false,
        target_type: 'account',
        group_type_index: null,
        is_canonical: false,
        options: null,
        source: null,
        created_at: '2026-01-01T00:00:00Z',
        created_by: 1,
        updated_at: null,
        references: [],
        has_workflow_reference: false,
    }

    beforeEach(() => {
        open.mockClear()
        deleteDefinition.mockClear()
        ;(useFeatureFlag as jest.Mock).mockReturnValue(false)
        description = null
        ;(useValues as jest.Mock).mockImplementation((logic) => {
            if (logic === customPropertyDefinitionsLogic) {
                return {
                    filteredDefinitions: [{ ...propertyDefinition, description }],
                    definitionsLoading: false,
                    searchTerm: '',
                    targetTypeFilter: 'all',
                    runsBySourceId: {},
                    runsCountBySourceId: {},
                    runsOffsetBySourceId: {},
                    runsSearchBySourceId: {},
                    runsLoadingBySourceId: {},
                    runsLoadFailedBySourceId: {},
                }
            }
            throw new Error('Unexpected logic')
        })
        ;(useActions as jest.Mock).mockReturnValue({
            openCreateModal: jest.fn(),
            openEditModal: jest.fn(),
            deleteDefinition,
            setSearchTerm: jest.fn(),
            setTargetTypeFilter: jest.fn(),
            setRunsSearch: jest.fn(),
            loadRuns: jest.fn(),
        })
    })

    afterEach(cleanup)

    it.each([false, true])('shows the clamped description on hover (rail: %s)', async (railEnabled) => {
        ;(useFeatureFlag as jest.Mock).mockReturnValue(railEnabled)
        description = longDescription
        const { getByRole, findByRole } = render(<CustomPropertiesConfig />)
        const preview = getByRole('button', { name: longDescription })

        expect(preview).toHaveClass('line-clamp-2')
        expect(preview.closest('table')?.getAttribute('data-slot')).toBe(railEnabled ? 'table' : null)
        await userEvent.hover(preview)
        const popup = await findByRole('dialog', { name: 'Full description' })
        expect(within(popup).getByText(longDescription)).toBeInTheDocument()
        expect(popup).not.toContainElement(document.activeElement)
    })

    it.each([false, true])('focuses the scroll area on keyboard open (rail: %s)', async (railEnabled) => {
        ;(useFeatureFlag as jest.Mock).mockReturnValue(railEnabled)
        description = longDescription
        const { getByRole, findByRole } = render(<CustomPropertiesConfig />)
        const preview = getByRole('button', { name: longDescription })

        preview.focus()
        await userEvent.keyboard('{Enter}')
        const popup = await findByRole('dialog', { name: 'Full description' })
        const scrollArea = within(popup).getByRole('region', { name: 'Description' })
        await waitFor(() => expect(scrollArea).toHaveFocus())
        expect(scrollArea).toHaveClass('overflow-y-auto')
        expect(scrollArea).toHaveTextContent(longDescription)

        await userEvent.keyboard('{Escape}')
        await waitFor(() => expect(preview).toHaveFocus())
    })

    it('shows workflow as the source without exposing a redacted workflow', () => {
        ;(useValues as jest.Mock).mockImplementation((logic) => {
            if (logic === customPropertyDefinitionsLogic) {
                return {
                    filteredDefinitions: [{ ...propertyDefinition, has_workflow_reference: true }],
                    definitionsLoading: false,
                    searchTerm: '',
                    targetTypeFilter: 'all',
                    runsBySourceId: {},
                    runsCountBySourceId: {},
                    runsOffsetBySourceId: {},
                    runsSearchBySourceId: {},
                    runsLoadingBySourceId: {},
                    runsLoadFailedBySourceId: {},
                }
            }
            throw new Error('Unexpected logic')
        })

        const { getAllByText, queryByText } = render(<CustomPropertiesConfig />)

        expect(getAllByText('Workflow')).toHaveLength(2)
        expect(queryByText('Visible workflow')).not.toBeInTheDocument()
    })

    it('opens a confirmation dialog before deleting a custom property', () => {
        render(<CustomPropertiesConfig />)

        const deleteButton = document.querySelector('[data-attr="delete-custom-property"]')
        expect(deleteButton).toBeInTheDocument()
        fireEvent.click(deleteButton as HTMLElement)

        expect(open).toHaveBeenCalledTimes(1)
        const dialog = open.mock.calls[0][0]
        const { container } = render(dialog.description)
        expect(container).toHaveTextContent('This action is irreversible.')
        expect(container).toHaveTextContent('All stored values for this custom property will be permanently deleted.')
        expect(deleteDefinition).not.toHaveBeenCalled()

        dialog.primaryButton.onClick()
        expect(deleteDefinition).toHaveBeenCalledWith({ id: propertyDefinition.id })
    })
})
