import posthog from 'posthog-js'

import { LemonDialog } from '@posthog/lemon-ui'

import { ExternalDataSourceSchema } from '~/types'

export function openBackfillHistoryDialog(
    schema: ExternalDataSourceSchema,
    onConfirm: (schema: ExternalDataSourceSchema) => Promise<void> | void
): void {
    posthog.capture('schema history backfill dialog opened')
    LemonDialog.open({
        title: `Backfill history for ${schema.table?.name ?? schema.name}?`,
        content: (
            <div className="text-sm text-secondary space-y-2">
                <p>
                    Syncs add the history the source offers for dates older than the earliest data this table already
                    holds. For App Store Connect, that date is checked for each app. No rows are deleted.
                </p>
                <p>
                    The source can take 1-2 days to prepare the history. When it is ready, one sync records which
                    history to load and adds no rows, and the next scheduled sync loads it. Until then, this table gets
                    no new rows. App Store Connect provides the history only to an API key with the Admin role.
                </p>
            </div>
        ),
        primaryButton: {
            children: 'Backfill history',
            onClick: () => onConfirm(schema),
        },
        secondaryButton: {
            children: 'Cancel',
            type: 'tertiary',
            onClick: () => posthog.capture('schema history backfill dialog cancelled'),
        },
        shouldAwaitSubmit: true,
    })
}
