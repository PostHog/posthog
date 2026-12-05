import { IconPlayFilled } from '@posthog/icons'

import { IconCancel } from 'lib/lemon-ui/icons'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { QuillNotebookCodeCellRunControl } from './QuillNotebookCodeCellRunControl'

export interface NotebookCodeCellRunControlProps {
    isRunning: boolean
    isInterrupting: boolean
    disabledReason: string | undefined
    tooltip: string
    onClick: () => void
}

export function NotebookCodeCellRunControl(props: NotebookCodeCellRunControlProps): JSX.Element {
    const quillSurface = useQuillSurface()
    if (quillSurface) {
        return <QuillNotebookCodeCellRunControl {...props} />
    }
    const { isRunning, isInterrupting, disabledReason, tooltip, onClick } = props
    return (
        <LemonButton
            data-attr="notebook-code-cell-run-button"
            size="xsmall"
            type="primary"
            icon={isRunning ? <IconCancel /> : <IconPlayFilled color="var(--success)" />}
            onClick={onClick}
            loading={isInterrupting}
            disabledReason={disabledReason}
            tooltip={tooltip}
        >
            {isRunning ? 'Cancel' : 'Run'}
        </LemonButton>
    )
}
