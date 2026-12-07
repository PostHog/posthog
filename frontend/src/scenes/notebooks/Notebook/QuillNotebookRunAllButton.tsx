import { IconPlay, IconStopFilled } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { useNotebookRunAll } from './useNotebookRunAll'

export function QuillNotebookRunAllButton(): JSX.Element | null {
    const { state, startRun, interruptRun } = useNotebookRunAll()

    if (!state) {
        return null
    }

    const stopping = state.mode === 'stop'
    return (
        <Button
            onClick={() => (stopping ? interruptRun() : startRun())}
            loading={state.loading}
            disabledReason={state.disabledReason}
            tooltip={state.tooltip}
            data-attr={stopping ? 'notebook-run-all-stop' : 'notebook-run-all'}
        >
            {stopping ? <IconStopFilled /> : <IconPlay />}
            {stopping ? 'Stop' : 'Run all'}
        </Button>
    )
}
