import { identifierToHuman } from 'lib/utils/strings'

import type { SuggestedMetricApi } from './generated/api.schemas'

const COMPLEXITY_LABELS: Record<number, string> = { 0: 'Unknown', 1: 'Low', 2: 'Medium', 3: 'High' }

export interface NewMetricPrefill {
    display_name: string
    name: string
    description: string
    sql: string
}

export function suggestedMetricPrefill(
    row: Pick<SuggestedMetricApi, 'name' | 'description' | 'sql'>
): NewMetricPrefill {
    return {
        display_name: identifierToHuman(row.name ?? ''),
        name: row.name ?? '',
        description: row.description,
        sql: row.sql,
    }
}

export function complexityLabel(complexity: number): string {
    return COMPLEXITY_LABELS[complexity] ?? COMPLEXITY_LABELS[0]
}
