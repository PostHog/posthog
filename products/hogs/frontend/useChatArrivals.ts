import { useRef } from 'react'

export function useChatArrivals(scope: string, ids: string[] | null): ReadonlySet<string> {
    const seen = useRef<{ scope: string; ids: ReadonlySet<string> }>()
    if (ids && seen.current?.scope !== scope) {
        seen.current = { scope, ids: new Set(ids) }
    }
    const known = seen.current?.scope === scope ? seen.current.ids : undefined
    return new Set(ids && known ? ids.filter((id) => !known.has(id)) : [])
}
