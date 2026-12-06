// PROTOTYPE (throwaway, branch prototype/messaging-overview-v2 only): the URL state of the v2 hub prototype.
// `?variant=A|B|C` picks the layout, `?open=modal|tab|drawer` how a row opens, `?section=` the shown view,
// and `?type=` / `?q=` / `?tag=` the Messages filters. Builds without VITE_PROTOTYPE=1 never read them.
import { useValues } from 'kea'
import { router } from 'kea-router'

export const PROTOTYPE_ENABLED = process.env.VITE_PROTOTYPE === '1'

export const VARIANTS = [
    { key: 'A', name: 'Unified tabs' },
    { key: 'B', name: 'Progressive canvas' },
    { key: 'C', name: '3-job workspace' },
] as const
export type VariantKey = (typeof VARIANTS)[number]['key']

export const OPEN_MODES = [
    { key: 'modal', label: 'Modal' },
    { key: 'tab', label: 'New tab' },
    { key: 'drawer', label: 'Drawer' },
] as const
export type OpenMode = (typeof OPEN_MODES)[number]['key']

export type TypeFilter = 'all' | 'workflow' | 'broadcast' | 'transactional'

/** Every search param the prototype owns, so the overview logic keeps them when it writes its own. */
export const PROTOTYPE_PARAM_KEYS = ['variant', 'open', 'section', 'type', 'q', 'tag'] as const

export interface PrototypeParams {
    variant: VariantKey
    open: OpenMode
    section: string
    type: TypeFilter
    q: string
    tag: string
}

export function readPrototypeParams(searchParams: Record<string, any>): PrototypeParams {
    const variant = VARIANTS.find((v) => v.key === String(searchParams.variant ?? '').toUpperCase())?.key ?? 'A'
    const open = OPEN_MODES.find((m) => m.key === searchParams.open)?.key ?? 'modal'
    const type = (['workflow', 'broadcast', 'transactional'] as const).find((t) => t === searchParams.type) ?? 'all'
    return {
        variant,
        open,
        section: typeof searchParams.section === 'string' ? searchParams.section : '',
        type,
        q: typeof searchParams.q === 'string' ? searchParams.q : '',
        tag: typeof searchParams.tag === 'string' ? searchParams.tag : '',
    }
}

export function usePrototypeParams(): PrototypeParams {
    const { searchParams } = useValues(router)
    return readPrototypeParams(searchParams)
}

/** Pins the prototype's params from the current URL onto params another writer is about to set. */
export function keepPrototypeParams(next: Record<string, any>): Record<string, any> {
    const current = router.values.searchParams
    const kept: Record<string, any> = {}
    for (const key of PROTOTYPE_PARAM_KEYS) {
        if (current[key] !== undefined && current[key] !== '') {
            kept[key] = current[key]
        }
    }
    return { ...next, ...kept }
}

export function setPrototypeParams(next: Partial<PrototypeParams>, { push = false } = {}): void {
    const { location, searchParams, hashParams } = router.values
    const merged: Record<string, any> = { ...searchParams, ...next }
    for (const key of PROTOTYPE_PARAM_KEYS) {
        if (merged[key] === '' || merged[key] === undefined || (key === 'type' && merged[key] === 'all')) {
            delete merged[key]
        }
    }
    if (push) {
        router.actions.push(location.pathname, merged, hashParams)
    } else {
        router.actions.replace(location.pathname, merged, hashParams)
    }
}
