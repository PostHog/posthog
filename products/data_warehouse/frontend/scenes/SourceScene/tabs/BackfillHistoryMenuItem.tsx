import { LemonButton, Tooltip } from '@posthog/lemon-ui'

import { ExternalDataSourceSchema } from '~/types'

import { openBackfillHistoryDialog } from './openBackfillHistoryDialog'

export function BackfillHistoryMenuItem({
    schema,
    backfillSchemaHistory,
}: {
    schema: ExternalDataSourceSchema
    backfillSchemaHistory?: (schema: ExternalDataSourceSchema) => Promise<void> | void
}): JSX.Element | null {
    if (!backfillSchemaHistory || !schema.history_backfill_available) {
        return null
    }

    return (
        <Tooltip title="Load the source's history from before this table's earliest data, without deleting any rows.">
            <LemonButton
                type="tertiary"
                size="xsmall"
                fullWidth
                data-attr="schema-row-backfill-history"
                disabledReason={schema.status === 'Running' ? 'A sync is already running' : undefined}
                onClick={() => openBackfillHistoryDialog(schema, backfillSchemaHistory)}
            >
                Backfill history
            </LemonButton>
        </Tooltip>
    )
}
