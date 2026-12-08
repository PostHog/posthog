import { objectsEqual } from 'lib/utils/objects'

import { CellLoads, rowsToRead } from './cellLoads'
import { createCellReader } from './cellReader'

// A kea logic's `cache`, which holds the reader's params, its refresh flag, the cell reader's latest reads and the
// disposables manager that aborts the reads of params no longer current.
type PageCellReaderCache = Record<string, any>
type PageCellReaderState = Record<string, any>

export type CellEntry<T> = [key: string, value: T]

export interface PageCellReaderOptions<Params, T> {
    cache: PageCellReaderCache
    /** Keeps this reader's state apart from another page cell reader's in the same logic, since both use its cache. */
    name?: string
    /** The loads on screen, so a key in flight or already read is not asked for again. */
    loads: () => CellLoads<T>
    /** Drops every load, because new params ask every key a new question. */
    paramsChanged: () => void
    requested: (keys: string[]) => void
    failed: (keys: string[]) => void
    loaded: (entries: CellEntry<T>[]) => void
    request: (keys: string[], params: Params, signal: AbortSignal) => Promise<CellEntry<T>[]>
}

export interface PageCellReader<Params> {
    /** Keeps the loads of these params, and drops them and aborts their reads for any other. */
    scopeTo: (params: Params) => void
    /** Reads the keys that have no load yet. */
    read: (keys: string[], params: Params) => Promise<void>
    /** The list started a reload, so the page it lands with is read again, keys already read or in flight included. */
    pageReloading: () => void
    pageFailed: () => void
    pageLoaded: (keys: string[], params: Params) => Promise<void>
}

/**
 * Reads a value for each key of a list's page, under params taken from the list's selection. A read for params that
 * are no longer current is aborted, fills nothing and reports nothing, and only the latest read of a key may fill it.
 * The logic's unmount aborts every read.
 */
export function createPageCellReader<Params, T>({
    cache,
    name,
    loads,
    paramsChanged,
    requested,
    failed,
    loaded,
    request,
}: PageCellReaderOptions<Params, T>): PageCellReader<Params> {
    const state: PageCellReaderState = name ? (cache[`pageCellReader:${name}`] ??= {}) : cache
    const scope = name ? `${name}:` : ''
    // Each change of params starts a new generation. The cell reader keys its latest reads by it, so a read for old
    // params never counts as the latest read of a key under the new ones.
    const currentGeneration = (): string => `${scope}${state.paramsGeneration ?? 0}`
    const isCurrent = (generation: string): boolean => generation === currentGeneration()
    const readCells = createCellReader<string, string, CellEntry<T>>({
        cache,
        idOf: (key) => key,
        itemIdOf: ([key]) => key,
        requested: (_generation, keys) => requested(keys),
        failed: (generation, keys) => {
            if (isCurrent(generation)) {
                failed(keys)
            }
        },
    })

    const scopeTo = (params: Params): void => {
        if (!objectsEqual(params, state.params)) {
            state.params = params
            state.paramsGeneration = (state.paramsGeneration ?? 0) + 1
            // Adding under the same key disposes the previous controller, which aborts the reads of the old params.
            cache.disposables.add(
                () => {
                    const controller = new AbortController()
                    state.paramsReads = controller
                    return () => controller.abort()
                },
                `${scope}pageCellReads`,
                { pauseOnPageHidden: false }
            )
            paramsChanged()
        }
    }

    const readKeys = async (keys: string[], params: Params, refresh: boolean): Promise<void> => {
        scopeTo(params)
        const generation = currentGeneration()
        const { signal } = state.paramsReads
        // A refresh asks again for keys still in flight too, and the cell reader lets only its newer read fill them.
        const toRead = refresh
            ? keys
            : rowsToRead(
                  keys.map((id) => ({ id })),
                  loads(),
                  false
              ).map((row) => row.id)
        await readCells(
            generation,
            toRead,
            async (rows) => ({ items: await request(rows, params, signal) }),
            (entries) => {
                if (isCurrent(generation)) {
                    loaded(entries)
                }
            }
        )
    }

    return {
        scopeTo,
        read: (keys, params) => readKeys(keys, params, false),
        pageReloading: () => {
            state.refreshOnNextPage = true
        },
        pageFailed: () => {
            state.refreshOnNextPage = false
        },
        pageLoaded: (keys, params) => {
            const refresh = !!state.refreshOnNextPage
            state.refreshOnNextPage = false
            return readKeys(keys, params, refresh)
        },
    }
}
