// PROTOTYPE (throwaway, branch prototype/messaging-overview-v2 only): the URL state of the v2 hub prototype.
// `?variant=A1|A2` picks the overview layout, `?open=drawer|modal|tab` how a row opens, `?section=` the tab and
// `?sub=` its inner tab. Each table keeps its facet query (`mq`, `aq`), its search text (`ms`, `as`) and its saved
// view (`mview`, `aview`) in short params, never a list of message ids. Builds without VITE_PROTOTYPE=1 never
// read them.
import { useValues } from 'kea'
import { router } from 'kea-router'

export const PROTOTYPE_ENABLED = process.env.VITE_PROTOTYPE === '1'

export const VARIANTS = [
    { key: 'A1', name: 'Alerts right, health below' },
    { key: 'A2', name: 'Health right, alerts and replays below' },
] as const
export type VariantKey = (typeof VARIANTS)[number]['key']

/** Round 1 links name A, B or C. They land on a Round 2 layout instead of an error. */
const VARIANT_ALIASES: Record<string, VariantKey> = { A: 'A1', B: 'A2', C: 'A1' }

export const OPEN_MODES = [
    { key: 'drawer', label: 'Drawer' },
    { key: 'modal', label: 'Modal' },
    { key: 'tab', label: 'New tab' },
] as const
export type OpenMode = (typeof OPEN_MODES)[number]['key']

/** Every search param the prototype owns, so the overview logic keeps them when it writes its own. */
export const PROTOTYPE_PARAM_KEYS = [
    'variant',
    'open',
    'section',
    'sub',
    'mq',
    'ms',
    'mview',
    'aq',
    'as',
    'aview',
] as const
export type PrototypeParamKey = (typeof PROTOTYPE_PARAM_KEYS)[number]

export interface PrototypeParams extends Record<PrototypeParamKey, string> {
    variant: VariantKey
    open: OpenMode
}

export function readPrototypeParams(searchParams: Record<string, any>): PrototypeParams {
    const raw = String(searchParams.variant ?? '').toUpperCase()
    const variant = VARIANTS.find((v) => v.key === raw)?.key ?? VARIANT_ALIASES[raw] ?? 'A1'
    const open = OPEN_MODES.find((m) => m.key === searchParams.open)?.key ?? 'drawer'
    const text = (key: string): string => (typeof searchParams[key] === 'string' ? searchParams[key] : '')
    return {
        variant,
        open,
        section: text('section'),
        sub: text('sub'),
        mq: text('mq'),
        ms: text('ms'),
        mview: text('mview'),
        aq: text('aq'),
        as: text('as'),
        aview: text('aview'),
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

export function setPrototypeParams(next: Partial<Record<PrototypeParamKey, string>>, { push = false } = {}): void {
    const { location, searchParams, hashParams } = router.values
    const merged: Record<string, any> = { ...searchParams, ...next }
    for (const key of PROTOTYPE_PARAM_KEYS) {
        if (merged[key] === '' || merged[key] === undefined) {
            delete merged[key]
        }
    }
    if (merged.open === 'drawer') {
        delete merged.open
    }
    if (push) {
        router.actions.push(location.pathname, merged, hashParams)
    } else {
        router.actions.replace(location.pathname, merged, hashParams)
    }
}
