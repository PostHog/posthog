import { LemonDialog } from '@posthog/lemon-ui'

import { pluralize } from 'lib/utils/strings'

import { ExternalDataSourceSchema } from '~/types'

function schemaLabel(schema: ExternalDataSourceSchema): string {
    return schema.label ?? schema.name
}

/** Warns that a resync of these tables re-imports only part of their history, or returns '' when none is limited. */
export function resyncHistoryLimitNote(schemas: ExternalDataSourceSchema[]): string {
    const limited = schemas.filter((schema) => schema.resync_history_limit_days != null)
    if (limited.length === 0) {
        return ''
    }
    if (schemas.length === 1) {
        return `A resync re-imports only the last ${pluralize(limited[0].resync_history_limit_days!, 'day')} of this table. Rows older than that are deleted and can't be imported again.`
    }
    const tables = limited
        .map((schema) => `${schemaLabel(schema)} (last ${pluralize(schema.resync_history_limit_days!, 'day')})`)
        .join(', ')
    return `Some tables re-import only recent history: ${tables}. Older rows in these tables are deleted and can't be imported again.`
}

/** Asks before a resync that loses history. A resync that restores everything runs at once, as before. */
export function confirmResyncHistoryLimit(schema: ExternalDataSourceSchema, onConfirm: () => void): void {
    const note = resyncHistoryLimitNote([schema])
    if (!note) {
        onConfirm()
        return
    }
    LemonDialog.open({
        title: `Delete ${schemaLabel(schema)} and resync?`,
        description: `The table is deleted and imported again. ${note}`,
        primaryButton: { children: 'Delete and resync', status: 'danger', onClick: onConfirm },
        secondaryButton: { children: 'Cancel', type: 'tertiary' },
    })
}
