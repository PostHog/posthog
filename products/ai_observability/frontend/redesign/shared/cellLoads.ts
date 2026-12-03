/** A value of a row that loads after the row, such as its person, previews or sentiment. */
export type TraceCellLoad<T> = { status: 'loading' } | { status: 'ready'; value: T } | { status: 'error' }

export type TraceCellStatus = TraceCellLoad<unknown>['status']

export type CellLoads<T> = ReadonlyMap<string, TraceCellLoad<T>>

// A row's cells are read right after the row lands, so a row with no entry yet is about to load.
export function statusOf(load: TraceCellLoad<unknown> | null | undefined): TraceCellStatus {
    return load?.status ?? 'loading'
}

export function valueOf<T>(load: TraceCellLoad<T> | null | undefined): T | null {
    return load?.status === 'ready' ? load.value : null
}

// A value on screen stays there while it is read again, as the rows do on a reload.
export function withRequested<T>(loads: CellLoads<T>, ids: string[]): CellLoads<T> {
    const next = new Map(loads)
    for (const id of ids) {
        if (next.get(id)?.status !== 'ready') {
            next.set(id, { status: 'loading' })
        }
    }
    return next
}

export function withFailed<T>(loads: CellLoads<T>, ids: string[]): CellLoads<T> {
    const next = new Map(loads)
    for (const id of ids) {
        if (next.get(id)?.status === 'loading') {
            next.set(id, { status: 'error' })
        }
    }
    return next
}

/** Fails the ids whatever they show, for a read whose failure makes a value already on screen stale. */
export function withEveryFailed<T>(loads: CellLoads<T>, ids: string[]): CellLoads<T> {
    const next = new Map(loads)
    for (const id of ids) {
        next.set(id, { status: 'error' })
    }
    return next
}

export function withLoaded<T>(loads: CellLoads<T>, values: [id: string, value: T][]): CellLoads<T> {
    const next = new Map(loads)
    for (const [id, value] of values) {
        next.set(id, { status: 'ready', value })
    }
    return next
}

/**
 * The rows whose cell is still to read. A row in flight is never asked for twice, so a failure only ever settles the
 * rows it was asked for. A refresh also reads the rows that are already read.
 */
export function rowsToRead<Row extends { id: string }>(
    rows: Row[],
    loads: CellLoads<unknown>,
    refresh: boolean
): Row[] {
    return rows.filter((row) => {
        const status = loads.get(row.id)?.status
        return status !== 'loading' && (refresh || status !== 'ready')
    })
}
