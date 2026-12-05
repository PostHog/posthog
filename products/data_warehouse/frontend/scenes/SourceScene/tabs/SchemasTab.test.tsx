import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'

import { initKeaTests } from '~/test/init'
import { AccessControlLevel, ExternalDataSourceSchema } from '~/types'

import { SchemaRowMore } from './SchemasTab'

const makeSchema = (overrides: Partial<ExternalDataSourceSchema> = {}): ExternalDataSourceSchema => ({
    id: 'schema-1',
    name: 'public.events',
    label: null,
    should_sync: true,
    incremental: false,
    sync_type: 'full_refresh',
    sync_time_of_day: null,
    latest_error: null,
    incremental_field: null,
    incremental_field_type: null,
    sync_frequency: '6hour',
    primary_key_columns: null,
    user_access_level: AccessControlLevel.Editor,
    ...overrides,
})

const rowMenu = (
    schema: ExternalDataSourceSchema,
    backfillSchemaHistory?: (schema: ExternalDataSourceSchema) => void
): JSX.Element => (
    <SchemaRowMore
        source={null}
        schema={schema}
        reloadSchema={jest.fn()}
        resyncSchema={jest.fn()}
        backfillSchemaHistory={backfillSchemaHistory}
        cancelSchema={jest.fn()}
        deleteTable={jest.fn()}
    />
)

const incrementalSchema = (historyBackfillAvailable: boolean): ExternalDataSourceSchema =>
    makeSchema({
        incremental: true,
        sync_type: 'incremental',
        incremental_field: 'processing_date',
        incremental_field_type: 'date',
        history_backfill_available: historyBackfillAvailable,
    })

describe('SchemaRowMore', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    it('keeps the menu open when a poll re-renders the row with a fresh schema object', () => {
        const schema = makeSchema()
        const { rerender } = render(rowMenu(schema))
        fireEvent.click(screen.getByLabelText('more'))
        expect(screen.getByText('Sync now')).toBeInTheDocument()

        rerender(rowMenu({ ...schema }))

        expect(screen.getByText('Sync now')).toBeInTheDocument()
    })

    it('closes and disables the menu when a poll revokes editor access', () => {
        const schema = makeSchema()
        const { rerender } = render(rowMenu(schema))
        fireEvent.click(screen.getByLabelText('more'))
        expect(screen.getByText('Sync now')).toBeInTheDocument()

        rerender(rowMenu({ ...schema, user_access_level: AccessControlLevel.Viewer }))

        expect(screen.queryByText('Sync now')).not.toBeInTheDocument()
        expect(screen.getByLabelText('more')).toHaveAttribute('aria-disabled', 'true')
    })

    it.each([
        { historyBackfillAvailable: true, withAction: true, shown: true },
        { historyBackfillAvailable: false, withAction: true, shown: false },
        { historyBackfillAvailable: true, withAction: false, shown: false },
    ])(
        'shows backfill history: $shown when available is $historyBackfillAvailable and the action is wired: $withAction',
        ({ historyBackfillAvailable, withAction, shown }) => {
            render(rowMenu(incrementalSchema(historyBackfillAvailable), withAction ? jest.fn() : undefined))
            fireEvent.click(screen.getByLabelText('more'))

            expect(screen.queryByText('Backfill history') !== null).toBe(shown)
        }
    )

    it('starts the history backfill once, only after the dialog is confirmed', async () => {
        const backfillSchemaHistory = jest.fn(() => new Promise<void>(() => {}))
        const schema = incrementalSchema(true)
        render(rowMenu(schema, backfillSchemaHistory))
        fireEvent.click(screen.getByLabelText('more'))
        fireEvent.click(screen.getByText('Backfill history'))

        expect(backfillSchemaHistory).not.toHaveBeenCalled()
        const dialog = await screen.findByText(/No rows are deleted/)
        expect(dialog).toHaveTextContent(/older than the earliest data this table already holds/)
        const confirm = within(dialog.closest('.LemonModal') as HTMLElement).getByText('Backfill history')
        fireEvent.click(confirm)
        fireEvent.click(confirm)

        expect(backfillSchemaHistory).toHaveBeenCalledTimes(1)
        expect(backfillSchemaHistory).toHaveBeenCalledWith(schema)
    })
})
