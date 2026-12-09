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

/**
 * Writes a grid of cells into a table from a start cell, the way a spreadsheet pastes a range.
 * The header row counts as the first row, and the table grows rows and columns to fit the grid.
 */
export function pasteTableCellGrid(
    node: NotebookTableBlockNode,
    position: TableCellPosition,
    grid: NotebookTableCell[][]
): { node: NotebookTableBlockNode; lastPosition: TableCellPosition } {
    const startRowIndex = position.section === 'header' ? 0 : position.rowIndex + 1
    const gridColumnCount = Math.max(1, ...grid.map((row) => row.length))
    const columnCount = Math.max(getTableColumnCount(node), position.columnIndex + gridColumnCount)
    const tableRows = [node.headers, ...node.rows].map((row) => normalizeTableRow(row, columnCount))
    while (tableRows.length < startRowIndex + grid.length) {
        tableRows.push(makeEmptyTableRow(columnCount))
    }

    grid.forEach((gridRow, gridRowIndex) => {
        gridRow.forEach((cell, gridColumnIndex) => {
            tableRows[startRowIndex + gridRowIndex][position.columnIndex + gridColumnIndex] = cell
        })
    })

    const lastRowIndex = startRowIndex + Math.max(0, grid.length - 1)
    const lastColumnIndex = position.columnIndex + Math.max(0, (grid[grid.length - 1]?.length ?? 1) - 1)
    return {
        node: {
            ...node,
            headers: tableRows[0],
            rows: tableRows.slice(1),
            alignments: node.alignments
                ? Array.from({ length: columnCount }, (_, index) => node.alignments?.[index])
                : undefined,
        },
        lastPosition:
            lastRowIndex === 0
                ? { section: 'header', rowIndex: 0, columnIndex: lastColumnIndex }
                : { section: 'body', rowIndex: lastRowIndex - 1, columnIndex: lastColumnIndex },
    }
}
