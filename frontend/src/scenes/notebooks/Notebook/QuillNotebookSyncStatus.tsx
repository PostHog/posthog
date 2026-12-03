import { useValues } from 'kea'

import { Spinner, Text, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { NotebookLogicProps, notebookLogic } from './notebookLogic'
import { NOTEBOOK_SYNC_STATUS_COPY } from './notebookSyncStatusCopy'

/**
 * The quill save state: quiet text that stays in place, so the toolbar never shifts when a save starts or ends.
 * The LemonUI `NotebookSyncInfo` hides itself a few seconds after a save instead.
 */
export function QuillNotebookSyncStatus(props: NotebookLogicProps): JSX.Element {
    const { syncStatus } = useValues(notebookLogic(props))
    const copy = NOTEBOOK_SYNC_STATUS_COPY[syncStatus]

    return (
        <Tooltip>
            <TooltipTrigger
                render={
                    <Text
                        size="xs"
                        variant="muted"
                        className="m-0 flex shrink-0 items-center gap-1 select-none"
                        data-attr="notebook-sync-status"
                    />
                }
            >
                {syncStatus === 'saving' && <Spinner className="size-3" />}
                <span>{copy.label}</span>
            </TooltipTrigger>
            <TooltipContent side="bottom">{copy.tooltip}</TooltipContent>
        </Tooltip>
    )
}
