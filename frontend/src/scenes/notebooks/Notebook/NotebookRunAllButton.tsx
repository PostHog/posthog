import { IconPlay, IconStopFilled } from '@posthog/icons'
import { LemonButton, LemonButtonProps } from '@posthog/lemon-ui'

import { useNotebookRunAll } from './useNotebookRunAll'

/** Runs every SQL and Python cell of the open notebook, in document order, or stops the run in progress. */
export const NotebookRunAllButton = (
    props: Pick<LemonButtonProps, 'children' | 'size' | 'type'>
): JSX.Element | null => {
    const { state, startRun, interruptRun } = useNotebookRunAll()

    if (!state) {
        return null
    }

    if (state.mode === 'stop') {
        return (
            <LemonButton
                {...props}
                onClick={() => interruptRun()}
                icon={<IconStopFilled />}
                loading={state.loading}
                disabledReason={state.disabledReason}
                tooltip={state.tooltip}
                data-attr="notebook-run-all-stop"
            >
                Stop
            </LemonButton>
        )
    }

    return (
        <LemonButton
            {...props}
            onClick={() => startRun()}
            icon={<IconPlay />}
            loading={state.loading}
            disabledReason={state.disabledReason}
            tooltip={state.tooltip}
            data-attr="notebook-run-all"
        >
            Run all
        </LemonButton>
    )
}
