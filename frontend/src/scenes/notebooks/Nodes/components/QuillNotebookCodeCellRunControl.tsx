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
            variant="outline"
            onClick={onClick}
            loading={isInterrupting}
            disabledReason={disabledReason}
            tooltip={tooltip}
        >
            {isRunning ? <IconCancel /> : <IconPlayFilled className="text-success-foreground" />}
            {isRunning ? 'Cancel' : 'Run'}
        </Button>
    )
}
