import type { DataHealthSignalKey } from './dataHealthSignals'

export interface DataHealthSignalCopy {
    label: string
    description: string
    /** Header of the time column. Each signal records a different moment, so each names its own. */
    timeLabel: string
}

export const SIGNAL_COPY: Record<DataHealthSignalKey, DataHealthSignalCopy> = {
    syncs: {
        label: 'Syncs and sources',
        description: 'Tables and sources that stopped syncing.',
        timeLabel: 'Last synced',
    },
    views: {
        label: 'Materialized views',
        description: 'Views whose last run failed.',
        timeLabel: 'Failed',
    },
    endpoints: {
        label: 'Endpoints',
        description: 'Active endpoints whose last materialization failed.',
        timeLabel: 'Last materialized',
    },
    destinations: {
        label: 'Destinations',
        description: 'Warehouse destinations that failed to receive rows.',
        timeLabel: 'Failed',
    },
}
