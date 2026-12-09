import { InsertMenuSelectionDirection, TableCellPosition } from './editorTypes'
import { NotebookTableBlockNode, NotebookTableCell } from './types'
import { getInlineText } from './utils'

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

function moveArrayItem<T>(items: T[], fromIndex: number, toIndex: number): T[] {
    const nextItems = [...items]
    const [item] = nextItems.splice(fromIndex, 1)
    nextItems.splice(toIndex, 0, item)
    return nextItems
}

export function moveTableRow(
    node: NotebookTableBlockNode,
    rowIndex: number,
    targetIndex: number
): NotebookTableBlockNode {
    if (rowIndex < 0 || rowIndex >= node.rows.length || targetIndex < 0 || targetIndex >= node.rows.length) {
        return node
    }

    const columnCount = getTableColumnCount(node)
    const rows = node.rows.map((row) => normalizeTableRow(row, columnCount))
    return { ...node, rows: moveArrayItem(rows, rowIndex, targetIndex) }
}

export function moveTableColumn(
    node: NotebookTableBlockNode,
    columnIndex: number,
    targetIndex: number
): NotebookTableBlockNode {
    const columnCount = getTableColumnCount(node)
    if (columnIndex < 0 || columnIndex >= columnCount || targetIndex < 0 || targetIndex >= columnCount) {
        return node
    }

    return {
        ...node,
        headers: moveArrayItem(normalizeTableRow(node.headers, columnCount), columnIndex, targetIndex),
        rows: node.rows.map((row) => moveArrayItem(normalizeTableRow(row, columnCount), columnIndex, targetIndex)),
        alignments: node.alignments
            ? moveArrayItem(
                  Array.from({ length: columnCount }, (_, index) => node.alignments?.[index]),
                  columnIndex,
                  targetIndex
              )
            : undefined,
    }
}
