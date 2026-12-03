import { NotebookSyncStatus } from '../types'

export const NOTEBOOK_SYNC_STATUS_COPY: Record<NotebookSyncStatus, { label: string; tooltip: string }> = {
    synced: {
        label: 'Saved',
        tooltip: 'All changes are saved.',
    },
    saving: {
        label: 'Saving',
        tooltip: 'The changes are being saved to PostHog.',
    },
    unsaved: {
        label: 'Edited',
        tooltip:
            'You have made changes that are saved to your browser. These will be persisted to PostHog periodically.',
    },
    local: {
        label: 'Local',
        tooltip: 'This notebook is just stored in your browser.',
    },
}
