import { objectsEqual } from 'lib/utils/objects'

import type { AiObservabilityTracesListParams, ErrorListItemApi, ToolListItemApi } from '../../generated/api.schemas'
import { ListRequestScope, listRequestParams } from '../lists/cursorPaging'
import type { ListFilters } from '../lists/listFiltersLogic'
import type { TraceCellLoad } from '../shared/cellLoads'
import { readLoadOf } from '../shared/drawerReads'
import type { LoadFailure } from '../trace/types'

// The server hands out an entity key as 16 lowercase hex digits of a hash of the error message or tool name.
const ENTITY_KEY = /^[0-9a-f]{16}$/

export type DiagnosticsDrawerParams = Pick<
    AiObservabilityTracesListParams,
    'date_from' | 'date_to' | 'properties' | 'filter_test_accounts'
>

/** The open entity's key, from the list's `key`, with the selection to read it in. */
export interface EntityRequest {
    key: string
    params: DiagnosticsDrawerParams
}

/** The row an entity opened from, with the selection the row was counted in. */
export interface EntitySeed<Item> {
    item: Item
    params: DiagnosticsDrawerParams
}

/** A value read for one request, so a value read for another entity or another selection is never shown. */
export interface ReadFor<T> {
    request: unknown
    value: T
}

/** The selection the list counted a row in, without the list's search, so the drawer and its traces agree with it. */
export function drawerReadParams(
    filters: ListFilters,
    scope: Omit<ListRequestScope, 'searchEnabled'>
): DiagnosticsDrawerParams {
    const { date_from, date_to, properties, filter_test_accounts } = listRequestParams(filters, {
        ...scope,
        searchEnabled: false,
    })
    return { date_from, date_to, properties, filter_test_accounts }
}

/** The key in a URL param when it can be a key the server handed out. The reads put it in an API path, so a value with
 * any other character, such as `../`, never reaches a request. */
export function entityKeyParam(value: string | null): string | null {
    return value !== null && ENTITY_KEY.test(value) ? value : null
}

export function valueFor<T>(read: ReadFor<T> | null, request: unknown): T | null {
    return read && request && objectsEqual(read.request, request) ? read.value : null
}

/** The drawer's row: the detail read for the request, else the row it opened from while that row's selection holds. */
export function shownItem<Item extends { key: string }>(
    detailItem: Item | null,
    seed: EntitySeed<Item> | null,
    request: EntityRequest | null,
    detailFailure: LoadFailure | null
): Item | null {
    if (detailFailure === 'not_found') {
        return null
    }
    const seedIsCurrent = !!seed && seed.item.key === request?.key && objectsEqual(seed.params, request.params)
    return detailItem ?? (seedIsCurrent ? seed.item : null)
}

/**
 * The first row with the open key, whatever selection read it. A key names one message or tool in every selection, so
 * the row's text is the open entity's, which scopes its traces.
 */
export function rowWithKey<Item extends { key: string }>(
    openKey: string | null,
    rows: (Item | null | undefined)[]
): Item | null {
    return rows.find((row): row is Item => !!row && row.key === openKey) ?? null
}

/** The core drawer logic types its rows for either kind, and only an error's row has a message. */
export function errorRowOf(row: ErrorListItemApi | ToolListItemApi | null | undefined): ErrorListItemApi | null {
    return row && 'message' in row ? row : null
}

/** The core drawer logic types its rows for either kind, and only a tool's row has a name. */
export function toolRowOf(row: ErrorListItemApi | ToolListItemApi | null | undefined): ToolListItemApi | null {
    return row && 'name' in row ? row : null
}

/** Recent traces need the entity's text, so without it they follow the detail read that would give it. */
export function recentTracesLoadOf<T>(
    value: T[] | null,
    failed: boolean,
    textKnown: boolean,
    detailFailure: LoadFailure | null
): TraceCellLoad<T[]> {
    if (!textKnown && detailFailure) {
        return detailFailure === 'not_found' ? { status: 'ready', value: [] } : { status: 'error' }
    }
    return readLoadOf(value, failed)
}
