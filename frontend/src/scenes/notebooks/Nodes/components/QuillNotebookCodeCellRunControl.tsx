import { IconPlayFilled } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { IconCancel } from 'lib/lemon-ui/icons'

import type { NotebookCodeCellRunControlProps } from './NotebookCodeCellRunControl'

export function QuillNotebookCodeCellRunControl({
    isRunning,
    isInterrupting,
    disabledReason,
    tooltip,
    onClick,
}: NotebookCodeCellRunControlProps): JSX.Element {
    return (
        <Button
            data-attr="notebook-code-cell-run-button"
            variant="primary"
            onClick={onClick}
            loading={isInterrupting}
            disabledReason={disabledReason}
            tooltip={tooltip}
        >
            {isRunning ? <IconCancel /> : <IconPlayFilled />}
            {isRunning ? 'Cancel' : 'Run'}
        </Button>
    )
}
