import clsx from 'clsx'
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
import { LemonButton, LemonDivider, LemonSelect } from '@posthog/lemon-ui'

import { IconArrowDown, IconArrowUp } from 'lib/lemon-ui/icons'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { NotebookJupyterShortcutsModal } from './NotebookJupyterShortcutsModal'
import {
    NOTEBOOK_JUPYTER_CELL_TYPE_OPTIONS,
    NotebookJupyterToolbarViewProps,
    useNotebookJupyterToolbarState,
} from './notebookJupyterToolbarState'
import { QuillNotebookJupyterToolbar } from './QuillNotebookJupyterToolbar'

export function NotebookJupyterToolbar({
    collapsedContainer,
}: {
    collapsedContainer?: HTMLElement | null
}): JSX.Element | null {
    const [isExpanded, setIsExpanded] = useState(false)
    const toolbarState = useNotebookJupyterToolbarState()
    const quillSurface = useQuillSurface()

    if (!toolbarState) {
        return null
    }

    const viewProps: NotebookJupyterToolbarViewProps = {
        state: toolbarState,
        isExpanded,
        onToggleExpanded: () => setIsExpanded(!isExpanded),
        hasCollapsedContainer: !!collapsedContainer,
    }
    const toolbar = (
        <>
            {quillSurface ? (
                <QuillNotebookJupyterToolbar {...viewProps} />
            ) : (
                <LemonNotebookJupyterToolbar {...viewProps} />
            )}
            <NotebookJupyterShortcutsModal />
        </>
    )

    return !isExpanded && collapsedContainer ? createPortal(toolbar, collapsedContainer) : toolbar
}

function LemonNotebookJupyterToolbar({
    state: toolbarState,
    isExpanded,
    onToggleExpanded,
    hasCollapsedContainer,
}: NotebookJupyterToolbarViewProps): JSX.Element {
    const { kernelStatus, showKernelInfo, isBusy } = toolbarState

    return (
        <div
            className={clsx(
                'NotebookJupyterToolbar flex max-w-full items-center gap-0.5 border rounded-xs bg-surface-primary',
                isExpanded ? 'sticky top-0 z-10 flex-wrap py-1 mb-2' : 'w-fit flex-nowrap',
                !isExpanded && !hasCollapsedContainer && 'ml-auto mb-2'
            )}
            // Keeps focus, and with it command mode, on the selected cell while a button is clicked.
            onMouseDown={(event) => event.preventDefault()}
            data-attr="notebook-jupyter-toolbar"
        >
            <LemonButton
                size="small"
                icon={<IconPlayFilled />}
                tooltip="Run the selected cell and select the next one (Shift+Enter)"
                aria-label="Run the selected cell"
                disabledReason={toolbarState.runCellDisabledReason}
                onClick={toolbarState.runCell}
                data-attr="notebook-jupyter-run-cell"
            />
            <LemonButton
                size="small"
                icon={<IconStopFilled />}
                tooltip="Interrupt the kernel (I, I)"
                aria-label="Interrupt the kernel"
                disabledReason={toolbarState.interruptDisabledReason}
                onClick={toolbarState.interrupt}
                data-attr="notebook-jupyter-interrupt"
            />
            <LemonButton
                size="small"
                icon={<IconRefresh />}
                tooltip="Restart the kernel (0, 0)"
                aria-label="Restart the kernel"
                disabledReason={toolbarState.restartDisabledReason}
                onClick={toolbarState.restart}
            />
            {isExpanded && (
                <>
                    <LemonDivider vertical className="mx-1 h-5" />
                    <LemonButton
                        size="small"
                        icon={<IconPlus />}
                        tooltip="Insert a cell below (B)"
                        aria-label="Insert a cell below"
                        onClick={toolbarState.insertCellBelow}
                        data-attr="notebook-jupyter-insert-cell"
                    />
                    <LemonButton
                        size="small"
                        icon={<IconArrowUp />}
                        tooltip="Move the selected cell up"
                        aria-label="Move the selected cell up"
                        disabledReason={toolbarState.moveDisabledReason}
                        onClick={toolbarState.moveUp}
                    />
                    <LemonButton
                        size="small"
                        icon={<IconArrowDown />}
                        tooltip="Move the selected cell down"
                        aria-label="Move the selected cell down"
                        disabledReason={toolbarState.moveDisabledReason}
                        onClick={toolbarState.moveDown}
                    />
                    <LemonDivider vertical className="mx-1 h-5" />
                    <LemonButton
                        size="small"
                        icon={<IconFastForward />}
                        tooltip="Restart the kernel and run all cells"
                        aria-label="Restart the kernel and run all cells"
                        disabledReason={toolbarState.restartAndRunAllDisabledReason}
                        onClick={toolbarState.restartAndRunAll}
                    />
                    <LemonDivider vertical className="mx-1 h-5" />
                    <LemonSelect
                        size="small"
                        value={toolbarState.activeCellType}
                        placeholder="-"
                        options={NOTEBOOK_JUPYTER_CELL_TYPE_OPTIONS}
                        disabledReason={toolbarState.cellTypeDisabledReason}
                        onChange={toolbarState.setCellType}
                        data-attr="notebook-jupyter-cell-type"
                    />
                    <div className="flex-1" />
                    <LemonButton
                        size="small"
                        icon={<IconKeyboard />}
                        tooltip="Keyboard shortcuts (H)"
                        aria-label="Keyboard shortcuts"
                        onClick={toolbarState.openShortcuts}
                        data-attr="notebook-jupyter-shortcuts"
                    />
                    <LemonButton
                        size="small"
                        tooltip={`Kernel status: ${kernelStatus}. Click to ${showKernelInfo ? 'hide' : 'show'} kernel details.`}
                        active={showKernelInfo}
                        onClick={toolbarState.toggleKernelInfo}
                        data-attr="notebook-jupyter-kernel-status"
                    >
                        <span className="flex items-center gap-2 text-xs text-secondary font-normal whitespace-nowrap">
                            <span>Python 3 (sandbox)</span>
                            <span
                                aria-label={`Kernel ${kernelStatus.toLowerCase()}`}
                                className={clsx(
                                    'inline-block size-3 rounded-full border-2 border-current',
                                    isBusy && 'bg-current'
                                )}
                            />
                        </span>
                    </LemonButton>
                </>
            )}
            <LemonButton
                size="small"
                icon={<IconChevronDown className={isExpanded ? 'rotate-180' : undefined} />}
                tooltip={isExpanded ? 'Show fewer notebook controls' : 'Show more notebook controls'}
                aria-label={isExpanded ? 'Show fewer notebook controls' : 'Show more notebook controls'}
                aria-expanded={isExpanded}
                onClick={onToggleExpanded}
                data-attr="notebook-jupyter-toggle-toolbar"
            />
        </div>
    )
}
