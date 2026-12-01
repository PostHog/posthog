// A spreadsheet splits pasted text on every tab and line break and ignores quotes, so a value holding one would start
// a new cell that `escapeFormulae` never saw. Leading breaks are dropped, not spaced, so a formula behind them is still
// first and still escaped. Downloaded files keep their line breaks: a quoted cell stays one cell.
function flattenCell<T>(cell: T): T | string {
    return typeof cell === 'string' ? cell.replace(/^[\t\r\n]+/, '').replace(/[\t\r\n]+/g, ' ') : cell
}

export function flattenCellsForPaste<T>(rows: T[][]): (T | string)[][]
export function flattenCellsForPaste<T>(rows: Record<string, T>[]): Record<string, T | string>[]
export function flattenCellsForPaste<T>(
    rows: (T[] | Record<string, T>)[]
): ((T | string)[] | Record<string, T | string>)[] {
    return rows.map((row) =>
        Array.isArray(row)
            ? row.map(flattenCell)
            : Object.fromEntries(Object.entries(row).map(([key, cell]) => [key, flattenCell(cell)]))
    )
}
