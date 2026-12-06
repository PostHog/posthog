// PROTOTYPE (throwaway): saved views for a prototype table. The table's facet query, search text and active view
// live in short URL params, and the custom views live in this browser's localStorage, so they survive a reload
// without a backend.
import { useValues } from 'kea'
import { useCallback, useEffect, useMemo, useState } from 'react'

import { teamLogic } from 'scenes/teamLogic'

import {
    FacetDefinition,
    FacetSearchValue,
    facetFilterKey,
    parseFacetQuery,
    serializeFacetQuery,
} from '../FacetSearchBar/facetQuery'
import { PrototypeParamKey, setPrototypeParams, usePrototypeParams } from '../prototypeParams'

export interface PrototypeSavedView {
    id: string
    name: string
    value: FacetSearchValue
    builtIn?: boolean
}

export interface PrototypeSavedViewsOptions<TItem> {
    /** Names the table in localStorage, such as `messages`. */
    storageKey: string
    builtIns: PrototypeSavedView[]
    facets: FacetDefinition<TItem>[]
    queryParam: PrototypeParamKey
    textParam: PrototypeParamKey
    viewParam: PrototypeParamKey
}

export interface PrototypeSavedViews {
    views: PrototypeSavedView[]
    activeView: PrototypeSavedView
    value: FacetSearchValue
    setValue: (value: FacetSearchValue) => void
    applyView: (view: PrototypeSavedView) => void
    isModified: boolean
    changes: string[]
    saveAs: (name: string) => void
    update: () => void
    rename: (name: string) => void
    remove: () => void
}

function signature(value: FacetSearchValue): string {
    return JSON.stringify([value.filters.map(facetFilterKey).sort(), value.text.trim().toLowerCase()])
}

function readStored(key: string): PrototypeSavedView[] {
    try {
        const parsed = JSON.parse(window.localStorage.getItem(key) ?? '[]')
        return Array.isArray(parsed)
            ? parsed.filter((view) => view && typeof view.id === 'string' && typeof view.name === 'string')
            : []
    } catch {
        return []
    }
}

export function usePrototypeSavedViews<TItem>({
    storageKey,
    builtIns,
    facets,
    queryParam,
    textParam,
    viewParam,
}: PrototypeSavedViewsOptions<TItem>): PrototypeSavedViews {
    const { currentTeamId } = useValues(teamLogic)
    const params = usePrototypeParams()
    const key = `prototype-messaging-views:${storageKey}:${currentTeamId ?? ''}`
    const [custom, setCustom] = useState<PrototypeSavedView[]>(() => readStored(key))

    useEffect(() => setCustom(readStored(key)), [key])

    const persist = useCallback(
        (next: PrototypeSavedView[]) => {
            setCustom(next)
            try {
                window.localStorage.setItem(key, JSON.stringify(next))
            } catch {
                // A full or blocked localStorage keeps the views for this page only.
            }
        },
        [key]
    )

    const views = useMemo(() => [...builtIns, ...custom], [builtIns, custom])
    const activeView = views.find((view) => view.id === params[viewParam]) ?? builtIns[0]
    const query = params[queryParam]
    const text = params[textParam]
    const value = useMemo(() => ({ filters: parseFacetQuery(query, facets), text }), [query, text, facets])

    const changes: string[] = []
    const viewFilters = activeView.value.filters.map(facetFilterKey).sort().join(' ')
    if (value.filters.map(facetFilterKey).sort().join(' ') !== viewFilters) {
        changes.push('filters')
    }
    if (value.text.trim().toLowerCase() !== activeView.value.text.trim().toLowerCase()) {
        changes.push('search')
    }

    const write = (view: PrototypeSavedView, next: FacetSearchValue): void =>
        setPrototypeParams({
            [viewParam]: view.id === builtIns[0].id ? '' : view.id,
            [queryParam]: serializeFacetQuery(next.filters),
            [textParam]: next.text,
        } as Partial<Record<PrototypeParamKey, string>>)

    return {
        views,
        activeView,
        value,
        setValue: (next) => write(activeView, next),
        applyView: (view) => write(view, view.value),
        isModified: signature(value) !== signature(activeView.value),
        changes,
        saveAs: (name) => {
            const view: PrototypeSavedView = { id: `v${Date.now().toString(36)}`, name, value }
            persist([...custom, view])
            write(view, value)
        },
        update: () => {
            if (!activeView.builtIn) {
                persist(custom.map((view) => (view.id === activeView.id ? { ...view, value } : view)))
            }
        },
        rename: (name) => persist(custom.map((view) => (view.id === activeView.id ? { ...view, name } : view))),
        remove: () => {
            persist(custom.filter((view) => view.id !== activeView.id))
            write(builtIns[0], builtIns[0].value)
        },
    }
}
