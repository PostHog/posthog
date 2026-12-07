import type { KeyboardEvent } from 'react'

import { InsertMenuSelectionDirection } from './editorTypes'
import { NotebookMode } from './types'

export interface AtomicBlockKeyDownOptions {
    mode: NotebookMode
    nodeId: string
    deleteNode: () => void
    deleteSelectedNotebookBlocks: () => boolean
    moveFocusToAdjacentNode: (nodeId: string, direction: InsertMenuSelectionDirection, offset: number) => boolean
    /** Enter without Shift. Cmd/Ctrl state is on the event. */
    onEnter: (event: KeyboardEvent<HTMLDivElement>) => void
}

/** The keyboard contract for notebook blocks that have no caret: delete, move focus, and Enter. */
export function handleAtomicBlockKeyDown(
    event: KeyboardEvent<HTMLDivElement>,
    {
        mode,
        nodeId,
        deleteNode,
        deleteSelectedNotebookBlocks,
        moveFocusToAdjacentNode,
        onEnter,
    }: AtomicBlockKeyDownOptions
): void {
    if (mode !== 'edit' || event.target !== event.currentTarget) {
        return
    }

    if (event.key === 'Backspace' || event.key === 'Delete') {
        event.preventDefault()
        if (!deleteSelectedNotebookBlocks()) {
            deleteNode()
        }
        return
    }

    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        if (moveFocusToAdjacentNode(nodeId, event.key === 'ArrowDown' ? 'next' : 'previous', 0)) {
            event.preventDefault()
        }
        return
    }

    if (event.key === 'Enter' && !event.shiftKey) {
        event.preventDefault()
        onEnter(event)
    }
}
