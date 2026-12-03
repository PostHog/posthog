import { IconPlus, IconTrash } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { IconArrowDown, IconArrowUp } from 'lib/lemon-ui/icons'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

type JupyterCellAction = {
    key: string
    label: string
    tooltip: string
    icon: JSX.Element
    onClick: () => void
}

function getJupyterCellActions({
    onMoveUp,
    onMoveDown,
    onInsertBelow,
    onDelete,
}: NotebookJupyterCellActionsProps): JupyterCellAction[] {
    return [
        {
            key: 'move-up',
            label: 'Move this cell up',
            tooltip: 'Move this cell up',
            icon: <IconArrowUp />,
            onClick: onMoveUp,
        },
        {
            key: 'move-down',
            label: 'Move this cell down',
            tooltip: 'Move this cell down',
            icon: <IconArrowDown />,
            onClick: onMoveDown,
        },
        {
            key: 'insert-below',
            label: 'Insert a cell below',
            tooltip: 'Insert a cell below (B)',
            icon: <IconPlus />,
            onClick: onInsertBelow,
        },
        {
            key: 'delete',
            label: 'Delete this cell',
            tooltip: 'Delete this cell (D, D)',
            icon: <IconTrash />,
            onClick: onDelete,
        },
    ]
}

type NotebookJupyterCellActionsProps = {
    onMoveUp: () => void
    onMoveDown: () => void
    onInsertBelow: () => void
    onDelete: () => void
}

/** JupyterLab's floating strip of cell actions, shown on the active cell. */
export function NotebookJupyterCellActions(props: NotebookJupyterCellActionsProps): JSX.Element {
    const quillSurface = useQuillSurface()
    const actions = getJupyterCellActions(props)

    return (
        <div className="MarkdownNotebook__jupyter-cell-actions" onMouseDown={(event) => event.preventDefault()}>
            {actions.map((action) =>
                quillSurface ? (
                    <Button
                        key={action.key}
                        size="icon-sm"
                        aria-label={action.label}
                        tooltip={action.tooltip}
                        onClick={action.onClick}
                    >
                        {action.icon}
                    </Button>
                ) : (
                    <LemonButton
                        key={action.key}
                        size="xsmall"
                        icon={action.icon}
                        tooltip={action.tooltip}
                        aria-label={action.label}
                        onClick={action.onClick}
                    />
                )
            )}
        </div>
    )
}
