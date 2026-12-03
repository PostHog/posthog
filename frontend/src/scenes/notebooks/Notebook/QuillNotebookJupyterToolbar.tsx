import { useState } from 'react'
import { createPortal } from 'react-dom'

import {
    IconChevronDown,
    IconFastForward,
    IconKeyboard,
    IconPlayFilled,
    IconPlus,
    IconRefresh,
    IconStopFilled,
} from '@posthog/icons'
import {
    Dot,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Toolbar,
    ToolbarButton,
    ToolbarGroup,
    ToolbarSeparator,
    cn,
} from '@posthog/quill'

import { IconArrowDown, IconArrowUp } from 'lib/lemon-ui/icons'

import { NotebookJupyterShortcutsModal } from './NotebookJupyterShortcutsModal'
import {
    NOTEBOOK_JUPYTER_CELL_TYPE_OPTIONS,
    NotebookJupyterCellType,
    NotebookJupyterToolbarState,
} from './notebookJupyterToolbarState'

type ToolButtonProps = {
    label: string
    tooltip?: string
    icon: JSX.Element
    disabledReason?: string
    onClick: () => void
    dataAttr?: string
}

function ToolButton({ label, tooltip, icon, disabledReason, onClick, dataAttr }: ToolButtonProps): JSX.Element {
    return (
        <ToolbarButton
            size="icon"
            aria-label={label}
            tooltip={tooltip ?? label}
            disabledReason={disabledReason}
            onClick={onClick}
            data-attr={dataAttr}
        >
            {icon}
        </ToolbarButton>
    )
}

function QuillJupyterCellTypeSelect({ state }: { state: NotebookJupyterToolbarState }): JSX.Element {
    return (
        <Select<NotebookJupyterCellType | null>
            items={NOTEBOOK_JUPYTER_CELL_TYPE_OPTIONS}
            value={state.activeCellType}
            onValueChange={state.setCellType}
        >
            <SelectTrigger
                className="w-32"
                aria-label="Cell type"
                disabledReason={state.cellTypeDisabledReason}
                data-attr="notebook-jupyter-cell-type"
            >
                <SelectValue placeholder="-" />
            </SelectTrigger>
            <SelectContent>
                {NOTEBOOK_JUPYTER_CELL_TYPE_OPTIONS.map((option) => (
                    <SelectItem key={option.value} value={option.value}>
                        {option.label}
                    </SelectItem>
                ))}
            </SelectContent>
        </Select>
    )
}

function QuillJupyterExpandedTools({ state }: { state: NotebookJupyterToolbarState }): JSX.Element {
    const { kernelStatus, showKernelInfo, isBusy } = state
    return (
        <>
            <ToolbarSeparator />
            <ToolbarGroup>
                <ToolButton
                    label="Insert a cell below"
                    tooltip="Insert a cell below (B)"
                    icon={<IconPlus />}
                    onClick={state.insertCellBelow}
                    dataAttr="notebook-jupyter-insert-cell"
                />
                <ToolButton
                    label="Move the selected cell up"
                    icon={<IconArrowUp />}
                    disabledReason={state.moveDisabledReason}
                    onClick={state.moveUp}
                />
                <ToolButton
                    label="Move the selected cell down"
                    icon={<IconArrowDown />}
                    disabledReason={state.moveDisabledReason}
                    onClick={state.moveDown}
                />
            </ToolbarGroup>
            <ToolbarSeparator />
            <ToolButton
                label="Restart the kernel and run all cells"
                icon={<IconFastForward />}
                disabledReason={state.restartAndRunAllDisabledReason}
                onClick={state.restartAndRunAll}
            />
            <ToolbarSeparator />
            <QuillJupyterCellTypeSelect state={state} />
            <div className="flex-1" />
            <ToolButton
                label="Keyboard shortcuts"
                tooltip="Keyboard shortcuts (H)"
                icon={<IconKeyboard />}
                onClick={state.openShortcuts}
                dataAttr="notebook-jupyter-shortcuts"
            />
            <ToolbarButton
                pressed={showKernelInfo}
                tooltip={`Kernel status: ${kernelStatus}. Click to ${showKernelInfo ? 'hide' : 'show'} kernel details.`}
                onClick={state.toggleKernelInfo}
                data-attr="notebook-jupyter-kernel-status"
            >
                <span>Python 3 (sandbox)</span>
                <Dot
                    variant={isBusy ? 'info' : 'default'}
                    pulse={isBusy}
                    role="img"
                    aria-label={`Kernel ${kernelStatus.toLowerCase()}`}
                />
            </ToolbarButton>
        </>
    )
}

export function QuillNotebookJupyterToolbar({
    state,
    collapsedContainer,
}: {
    state: NotebookJupyterToolbarState
    collapsedContainer?: HTMLElement | null
}): JSX.Element {
    const [isExpanded, setIsExpanded] = useState(false)
    const toggleLabel = isExpanded ? 'Show fewer notebook controls' : 'Show more notebook controls'

    const toolbar = (
        <>
            <Toolbar
                aria-label="Notebook controls"
                className={cn(
                    'NotebookJupyterToolbar max-w-full rounded-md border border-border bg-card p-0.5',
                    isExpanded ? 'sticky top-0 z-10 mb-2' : 'w-fit flex-nowrap',
                    !isExpanded && !collapsedContainer && 'ms-auto mb-2'
                )}
                // Keeps focus, and with it command mode, on the selected cell while a button is clicked.
                onMouseDown={(event) => event.preventDefault()}
                data-attr="notebook-jupyter-toolbar"
            >
                <ToolButton
                    label="Run the selected cell"
                    tooltip="Run the selected cell and select the next one (Shift+Enter)"
                    icon={<IconPlayFilled />}
                    disabledReason={state.runCellDisabledReason}
                    onClick={state.runCell}
                    dataAttr="notebook-jupyter-run-cell"
                />
                <ToolButton
                    label="Interrupt the kernel"
                    tooltip="Interrupt the kernel (I, I)"
                    icon={<IconStopFilled />}
                    disabledReason={state.interruptDisabledReason}
                    onClick={state.interrupt}
                    dataAttr="notebook-jupyter-interrupt"
                />
                <ToolButton
                    label="Restart the kernel"
                    tooltip="Restart the kernel (0, 0)"
                    icon={<IconRefresh />}
                    disabledReason={state.restartDisabledReason}
                    onClick={state.restart}
                />
                {isExpanded && <QuillJupyterExpandedTools state={state} />}
                <ToolbarButton
                    size="icon"
                    aria-label={toggleLabel}
                    tooltip={toggleLabel}
                    aria-expanded={isExpanded}
                    onClick={() => setIsExpanded(!isExpanded)}
                    data-attr="notebook-jupyter-toggle-toolbar"
                >
                    <IconChevronDown className={isExpanded ? 'rotate-180' : undefined} />
                </ToolbarButton>
            </Toolbar>
            <NotebookJupyterShortcutsModal />
        </>
    )

    return !isExpanded && collapsedContainer ? createPortal(toolbar, collapsedContainer) : toolbar
}
