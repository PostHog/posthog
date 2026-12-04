import clsx from 'clsx'
import { KeyboardEvent } from 'react'

import { handleAtomicBlockKeyDown } from './atomicBlockKeyDown'
import { InsertMenuSelectionDirection } from './editorTypes'
import { NotebookComponentBlockNode, NotebookMode } from './types'

export function DividerBlock({
    node,
    mode,
    isSelected,
    setBlockRef,
    deleteNode,
    deleteSelectedNotebookBlocks,
    insertParagraphAfterNode,
    moveFocusToAdjacentNode,
}: {
    node: NotebookComponentBlockNode
    mode: NotebookMode
    isSelected: boolean
    setBlockRef: (element: HTMLElement | null) => void
    deleteNode: () => void
    deleteSelectedNotebookBlocks: () => boolean
    insertParagraphAfterNode: () => void
    moveFocusToAdjacentNode: (nodeId: string, direction: InsertMenuSelectionDirection, offset: number) => boolean
}): JSX.Element {
    const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>): void =>
        handleAtomicBlockKeyDown(event, {
            mode,
            nodeId: node.id,
            deleteNode,
            deleteSelectedNotebookBlocks,
            moveFocusToAdjacentNode,
            onEnter: insertParagraphAfterNode,
        })

    return (
        <div
            className={clsx(
                'MarkdownNotebook__divider-block',
                isSelected && 'MarkdownNotebook__divider-block--selected'
            )}
            ref={setBlockRef}
            contentEditable={false}
            tabIndex={mode === 'edit' ? 0 : undefined}
            role="separator"
            aria-label="Divider"
            onKeyDown={handleKeyDown}
        >
            <hr />
        </div>
    )
}
