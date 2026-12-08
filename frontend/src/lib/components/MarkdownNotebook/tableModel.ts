import { InsertMenuSelectionDirection, TableCellPosition } from './editorTypes'
import { splitInlineNodesAt } from './inlineContent'
import { NotebookInlineNode, NotebookTableBlockNode, NotebookTableCell } from './types'
import { getInlineText, normalizeInlineNodes } from './utils'

export type TableCellSelectionRange = {
    position: TableCellPosition
    start: number
    end: number
}

export function getTableCellRefKey(nodeId: string, position: TableCellPosition): string {
    return `${nodeId}:${position.section}:${String(position.rowIndex)}:${String(position.columnIndex)}`
}

export function getTableColumnCount(node: NotebookTableBlockNode): number {
    return Math.max(1, node.headers.length, node.alignments?.length ?? 0, ...node.rows.map((row) => row.length))
}

export function normalizeTableRow(row: NotebookTableCell[], columnCount: number): NotebookTableCell[] {
    return Array.from({ length: columnCount }, (_, index) => row[index] ?? { children: [] })
}

export function makeEmptyTableRow(columnCount: number): NotebookTableCell[] {
    return Array.from({ length: columnCount }, () => ({ children: [] }))
}

export function isTableEmpty(node: NotebookTableBlockNode): boolean {
    return [node.headers, ...node.rows].every((row) => row.every((cell) => !getInlineText(cell.children).length))
}

export function getTableCellPositions(node: NotebookTableBlockNode): TableCellPosition[] {
    const columnCount = getTableColumnCount(node)
    return [
        ...Array.from({ length: columnCount }, (_, columnIndex) => ({
            section: 'header' as const,
            rowIndex: 0,
            columnIndex,
        })),
        ...node.rows.flatMap((_, rowIndex) =>
            Array.from({ length: columnCount }, (_, columnIndex) => ({
                section: 'body' as const,
                rowIndex,
                columnIndex,
            }))
        ),
    ]
}

export function getTableEdgeCellPosition(
    node: NotebookTableBlockNode,
    direction: InsertMenuSelectionDirection
): TableCellPosition | null {
    const positions = getTableCellPositions(node)
    return direction === 'next' ? (positions[0] ?? null) : (positions[positions.length - 1] ?? null)
}

export function getTableCellAtPosition(
    node: NotebookTableBlockNode,
    position: TableCellPosition
): NotebookTableCell | undefined {
    if (position.section === 'header') {
        return node.headers[position.columnIndex]
    }
    return node.rows[position.rowIndex]?.[position.columnIndex]
}

export function tableCellPositionsEqual(left: TableCellPosition, right: TableCellPosition): boolean {
    return left.section === right.section && left.rowIndex === right.rowIndex && left.columnIndex === right.columnIndex
}

export function getTableCellPositionFromElement(element: HTMLElement): TableCellPosition | null {
    const section = element.dataset.markdownNotebookTableSection
    const rowIndex = Number(element.dataset.markdownNotebookTableRowIndex)
    const columnIndex = Number(element.dataset.markdownNotebookTableColumnIndex)
    if ((section !== 'header' && section !== 'body') || !Number.isInteger(rowIndex) || !Number.isInteger(columnIndex)) {
        return null
    }

    return { section, rowIndex, columnIndex }
}

/**
 * Deletes a text selection that spans several cells of one table. Unlike list items, cells cannot
 * merge, so every selected cell keeps its place and loses only its selected text. The replacement
 * text goes into the first selected cell, where the caret lands.
 */
export function deleteTableCellSelectionRanges(
    node: NotebookTableBlockNode,
    ranges: TableCellSelectionRange[],
    replacementText: string = ''
): NotebookTableBlockNode {
    const columnCount = getTableColumnCount(node)
    const headers = normalizeTableRow(node.headers, columnCount)
    const rows = node.rows.map((row) => normalizeTableRow(row, columnCount))

    ranges.forEach((range, index) => {
        const row = range.position.section === 'header' ? headers : rows[range.position.rowIndex]
        const cell = row?.[range.position.columnIndex]
        if (!cell) {
            return
        }

        const [beforeSelection] = splitInlineNodesAt(cell.children, range.start)
        const [, afterSelection] = splitInlineNodesAt(cell.children, range.end)
        const insertedChildren: NotebookInlineNode[] =
            index === 0 && replacementText ? [{ type: 'text', text: replacementText }] : []
        row[range.position.columnIndex] = {
            ...cell,
            children: normalizeInlineNodes([...beforeSelection, ...insertedChildren, ...afterSelection]),
        }
    })

    return { ...node, headers, rows }
}
