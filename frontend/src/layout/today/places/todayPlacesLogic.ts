import { MakeLogicType, actions, afterMount, connect, kea, listeners, path, reducers, selectors } from 'kea'
import { router } from 'kea-router'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { FeatureFlagsSet, featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { TodayRailPane, railPaneForPath, todayShellLogic } from '../todayShellLogic'
import { TODAY_USER_PERSIST_OPTIONS } from '../todayUserPersistOptions'
import {
    TodayPlace,
    TodayPlaceItem,
    TodayPlaceItemDraft,
    defaultPlaces,
    newPlaceId,
    placeContains,
    placeMatchStrength,
    placeSeedFor,
    withId,
} from './todayPlaces'

export type TodayLegacyPane = 'products' | 'settings'

export interface TodayPlaceEditTarget {
    placeId: string
    itemId?: string
}

export interface todayPlacesLogicValues {
    featureFlags: FeatureFlagsSet
    sidebarVisible: boolean
    storedPlaces: TodayPlace[] | null
    places: TodayPlace[]
    activePlaceId: string
    activePlace: TodayPlace | null
    legacyPane: TodayLegacyPane | null
    placesEnabled: boolean
    editTarget: TodayPlaceEditTarget | null
    editMode: boolean
    collapsed: string[]
    isCollapsed: (key: string) => boolean
    dropTargetPlaceId: string | null
}

export interface todayPlacesLogicActions {
    setPlaces: (places: TodayPlace[], undoLabel?: string) => { places: TodayPlace[]; undoLabel?: string }
    openPlace: (placeId: string) => { placeId: string }
    setActivePlaceId: (placeId: string) => { placeId: string }
    openLegacyPane: (pane: TodayLegacyPane) => { pane: TodayLegacyPane }
    setLegacyPane: (pane: TodayLegacyPane | null) => { pane: TodayLegacyPane | null }
    createPlace: (
        draft?: TodayPlaceItemDraft | null,
        index?: number
    ) => { draft: TodayPlaceItemDraft | null; index?: number }
    updatePlace: (placeId: string, patch: Partial<TodayPlace>) => { placeId: string; patch: Partial<TodayPlace> }
    duplicatePlace: (placeId: string) => { placeId: string }
    removePlace: (placeId: string) => { placeId: string }
    movePlace: (placeId: string, toIndex: number) => { placeId: string; toIndex: number }
    addItem: (
        placeId: string,
        draft: TodayPlaceItemDraft,
        index?: number
    ) => { placeId: string; draft: TodayPlaceItemDraft; index?: number }
    updateItem: (
        placeId: string,
        itemId: string,
        patch: Partial<TodayPlaceItem>
    ) => { placeId: string; itemId: string; patch: Partial<TodayPlaceItem> }
    removeItem: (placeId: string, itemId: string, silent?: boolean) => { placeId: string; itemId: string; silent?: boolean }
    moveItem: (
        fromPlaceId: string,
        itemId: string,
        toPlaceId: string,
        index: number | undefined,
        copy: boolean
    ) => { fromPlaceId: string; itemId: string; toPlaceId: string; index: number | undefined; copy: boolean }
    resetPlaces: () => { value: true }
    setEditTarget: (target: TodayPlaceEditTarget | null) => { target: TodayPlaceEditTarget | null }
    setEditMode: (editMode: boolean) => { editMode: boolean }
    toggleCollapsed: (key: string) => { key: string }
    setDropTargetPlaceId: (placeId: string | null) => { placeId: string | null }
    syncToPath: (pathname: string) => { pathname: string }
}

export type todayPlacesLogicType = MakeLogicType<todayPlacesLogicValues, todayPlacesLogicActions>

function replacePlace(places: TodayPlace[], placeId: string, update: (place: TodayPlace) => TodayPlace): TodayPlace[] {
    return places.map((place) => (place.id === placeId ? update(place) : place))
}

function hasLink(place: TodayPlace, draft: TodayPlaceItemDraft): boolean {
    return (
        draft.kind === 'link' &&
        place.items.some((item) => item.kind === 'link' && item.href === draft.href && !item.type === !draft.type)
    )
}

function leadEnd(items: TodayPlaceItem[]): number {
    const firstSection = items.findIndex((item) => item.kind === 'section')
    return firstSection < 0 ? items.length : firstSection
}

function insertAt<T>(list: T[], value: T, index?: number): T[] {
    const at = index === undefined ? list.length : Math.max(0, Math.min(index, list.length))
    return [...list.slice(0, at), value, ...list.slice(at)]
}

export const todayPlacesLogic = kea<todayPlacesLogicType>([
    path(['layout', 'today', 'places', 'todayPlacesLogic']),
    connect(() => ({
        values: [featureFlagLogic, ['featureFlags'], todayShellLogic, ['sidebarVisible']],
        actions: [router, ['locationChanged']],
    })),
    actions({
        setPlaces: (places: TodayPlace[], undoLabel?: string) => ({ places, undoLabel }),
        openPlace: (placeId: string) => ({ placeId }),
        setActivePlaceId: (placeId: string) => ({ placeId }),
        openLegacyPane: (pane: TodayLegacyPane) => ({ pane }),
        setLegacyPane: (pane: TodayLegacyPane | null) => ({ pane }),
        createPlace: (draft: TodayPlaceItemDraft | null = null, index?: number) => ({ draft, index }),
        updatePlace: (placeId: string, patch: Partial<TodayPlace>) => ({ placeId, patch }),
        duplicatePlace: (placeId: string) => ({ placeId }),
        removePlace: (placeId: string) => ({ placeId }),
        movePlace: (placeId: string, toIndex: number) => ({ placeId, toIndex }),
        addItem: (placeId: string, draft: TodayPlaceItemDraft, index?: number) => ({ placeId, draft, index }),
        updateItem: (placeId: string, itemId: string, patch: Partial<TodayPlaceItem>) => ({ placeId, itemId, patch }),
        removeItem: (placeId: string, itemId: string, silent?: boolean) => ({ placeId, itemId, silent }),
        moveItem: (fromPlaceId: string, itemId: string, toPlaceId: string, index: number | undefined, copy: boolean) => ({
            fromPlaceId,
            itemId,
            toPlaceId,
            index,
            copy,
        }),
        resetPlaces: true,
        setEditTarget: (target: TodayPlaceEditTarget | null) => ({ target }),
        setEditMode: (editMode: boolean) => ({ editMode }),
        toggleCollapsed: (key: string) => ({ key }),
        setDropTargetPlaceId: (placeId: string | null) => ({ placeId }),
        syncToPath: (pathname: string) => ({ pathname }),
    }),
    reducers({
        storedPlaces: [
            null as TodayPlace[] | null,
            TODAY_USER_PERSIST_OPTIONS,
            {
                setPlaces: (_, { places }) => places,
                resetPlaces: () => null,
            },
        ],
        activePlaceId: [
            'home',
            TODAY_USER_PERSIST_OPTIONS,
            {
                setActivePlaceId: (_, { placeId }) => placeId,
            },
        ],
        legacyPane: [
            null as TodayLegacyPane | null,
            {
                setLegacyPane: (_, { pane }) => pane,
                setActivePlaceId: () => null,
            },
        ],
        editTarget: [
            null as TodayPlaceEditTarget | null,
            {
                setEditTarget: (_, { target }) => target,
            },
        ],
        editMode: [
            false,
            {
                setEditMode: (_, { editMode }) => editMode,
                setActivePlaceId: () => false,
            },
        ],
        collapsed: [
            [] as string[],
            TODAY_USER_PERSIST_OPTIONS,
            {
                toggleCollapsed: (state, { key }) =>
                    state.includes(key) ? state.filter((other) => other !== key) : [...state, key],
            },
        ],
        dropTargetPlaceId: [
            null as string | null,
            {
                setDropTargetPlaceId: (_, { placeId }) => placeId,
            },
        ],
    }),
    selectors({
        placesEnabled: [
            (s) => [s.featureFlags],
            (featureFlags: FeatureFlagsSet): boolean =>
                !!featureFlags[FEATURE_FLAGS.TODAY_RAIL_NAV] && !!featureFlags[FEATURE_FLAGS.TODAY_CUSTOM_PLACES],
        ],
        places: [
            (s) => [s.storedPlaces],
            (storedPlaces: TodayPlace[] | null): TodayPlace[] => storedPlaces ?? defaultPlaces(),
        ],
        activePlace: [
            (s) => [s.places, s.activePlaceId],
            (places: TodayPlace[], activePlaceId: string): TodayPlace | null =>
                places.find((place) => place.id === activePlaceId) ?? places[0] ?? null,
        ],
        isCollapsed: [(s) => [s.collapsed], (collapsed: string[]) => (key: string) => collapsed.includes(key)],
    }),
    listeners(({ actions, values }) => ({
        setPlaces: ({ undoLabel }, _, __, previousState) => {
            if (!undoLabel) {
                return
            }
            const previous = todayPlacesLogic.selectors.places(previousState)
            lemonToast.success(undoLabel, {
                button: { label: 'Undo', action: () => actions.setPlaces(previous) },
            })
        },
        openPlace: ({ placeId }) => {
            const place = values.places.find((candidate) => candidate.id === placeId)
            if (!place) {
                return
            }
            const shell = todayShellLogic.findMounted()
            if (values.activePlace?.id === placeId && !values.legacyPane && values.sidebarVisible) {
                shell?.actions.toggleSidebar('rail')
                return
            }
            actions.setActivePlaceId(placeId)
            posthog.capture('today place opened', { builtin: place.builtin ?? null, items: place.items.length })
            if (place.homeHref && !placeContains(place, router.values.location.pathname)) {
                router.actions.push(place.homeHref)
            }
            shell?.actions.setSidebarOpen(true)
        },
        openLegacyPane: ({ pane }) => {
            const shell = todayShellLogic.findMounted()
            if (values.legacyPane === pane && values.sidebarVisible) {
                shell?.actions.toggleSidebar('rail')
                return
            }
            actions.setLegacyPane(pane)
            shell?.actions.showPane(pane as TodayRailPane)
        },
        createPlace: ({ draft, index }) => {
            const seed = draft ? placeSeedFor(draft) : { name: 'New place', icon: 'star' }
            const place: TodayPlace = {
                id: newPlaceId(),
                name: seed.name,
                icon: seed.icon,
                items: draft ? [withId(draft)] : [],
                showPinned: true,
                showRecents: true,
            }
            actions.setPlaces(insertAt(values.places, place, index))
            actions.setActivePlaceId(place.id)
            todayShellLogic.findMounted()?.actions.setSidebarOpen(true)
            actions.setEditTarget({ placeId: place.id })
            posthog.capture('today place created', { from_drop: !!draft })
        },
        updatePlace: ({ placeId, patch }) => {
            actions.setPlaces(replacePlace(values.places, placeId, (place) => ({ ...place, ...patch })))
        },
        duplicatePlace: ({ placeId }) => {
            const index = values.places.findIndex((place) => place.id === placeId)
            const source = values.places[index]
            if (!source) {
                return
            }
            const copy: TodayPlace = {
                ...source,
                id: newPlaceId(),
                name: `${source.name} copy`,
                builtin: undefined,
                homeHref: undefined,
                items: source.items.map((item) => ({ ...item, id: newPlaceId() })),
            }
            actions.setPlaces(insertAt(values.places, copy, index + 1))
            actions.setActivePlaceId(copy.id)
            actions.setEditTarget({ placeId: copy.id })
        },
        removePlace: ({ placeId }) => {
            if (values.places.length <= 1) {
                lemonToast.info('Keep at least one place on the rail')
                return
            }
            const place = values.places.find((candidate) => candidate.id === placeId)
            const rest = values.places.filter((candidate) => candidate.id !== placeId)
            actions.setPlaces(rest, `Removed ${place?.name ?? 'place'}`)
            if (values.activePlaceId === placeId) {
                actions.setActivePlaceId(rest[0].id)
            }
        },
        movePlace: ({ placeId, toIndex }) => {
            const from = values.places.findIndex((place) => place.id === placeId)
            if (from < 0) {
                return
            }
            const moved = values.places[from]
            const rest = values.places.filter((place) => place.id !== placeId)
            const target = toIndex > from ? toIndex - 1 : toIndex
            if (target === from) {
                return
            }
            actions.setPlaces(insertAt(rest, moved, target))
        },
        addItem: ({ placeId, draft, index }) => {
            const place = values.places.find((candidate) => candidate.id === placeId)
            if (!place) {
                return
            }
            if (hasLink(place, draft)) {
                lemonToast.info(`${draft.kind === 'link' ? draft.label : 'It'} is already in ${place.name}`)
                return
            }
            const item = withId(draft)
            actions.setPlaces(
                replacePlace(values.places, placeId, (current) => ({
                    ...current,
                    items: insertAt(current.items, item, index ?? leadEnd(current.items)),
                })),
                index === undefined && values.activePlaceId !== placeId ? `Added to ${place.name}` : undefined
            )
            posthog.capture('today place item added', { kind: draft.kind, record: draft.kind === 'link' && !!draft.type })
            if (item.kind === 'section') {
                actions.setEditTarget({ placeId, itemId: item.id })
            }
        },
        updateItem: ({ placeId, itemId, patch }) => {
            actions.setPlaces(
                replacePlace(values.places, placeId, (place) => ({
                    ...place,
                    items: place.items.map((item) =>
                        item.id === itemId ? ({ ...item, ...patch } as TodayPlaceItem) : item
                    ),
                }))
            )
        },
        removeItem: ({ placeId, itemId, silent }) => {
            const place = values.places.find((candidate) => candidate.id === placeId)
            actions.setPlaces(
                replacePlace(values.places, placeId, (current) => ({
                    ...current,
                    items: current.items.filter((item) => item.id !== itemId),
                })),
                silent ? undefined : `Removed from ${place?.name ?? 'place'}`
            )
        },
        moveItem: ({ fromPlaceId, itemId, toPlaceId, index, copy }) => {
            const from = values.places.find((place) => place.id === fromPlaceId)
            const item = from?.items.find((candidate) => candidate.id === itemId)
            if (!from || !item) {
                return
            }
            if (fromPlaceId === toPlaceId) {
                const currentIndex = from.items.indexOf(item)
                const rest = from.items.filter((candidate) => candidate.id !== itemId)
                const target = index === undefined ? rest.length : index > currentIndex ? index - 1 : index
                actions.setPlaces(replacePlace(values.places, fromPlaceId, (place) => ({ ...place, items: insertAt(rest, item, target) })))
                return
            }
            const to = values.places.find((place) => place.id === toPlaceId)
            if (!to) {
                return
            }
            const { id: _, ...draft } = item
            if (hasLink(to, draft as TodayPlaceItemDraft)) {
                lemonToast.info(`${'label' in item ? item.name || item.label : 'It'} is already in ${to.name}`)
                return
            }
            let next = replacePlace(values.places, toPlaceId, (place) => ({
                ...place,
                items: insertAt(place.items, withId(draft as TodayPlaceItemDraft), index ?? leadEnd(place.items)),
            }))
            if (!copy) {
                next = replacePlace(next, fromPlaceId, (place) => ({
                    ...place,
                    items: place.items.filter((candidate) => candidate.id !== itemId),
                }))
            }
            actions.setPlaces(next, `${copy ? 'Copied' : 'Moved'} to ${to.name}`)
        },
        resetPlaces: (_, __, ___, previousState) => {
            const previous = todayPlacesLogic.selectors.storedPlaces(previousState)
            actions.setActivePlaceId('home')
            lemonToast.success('Rail reset to defaults', {
                button: previous ? { label: 'Undo', action: () => actions.setPlaces(previous) } : undefined,
            })
        },
        locationChanged: ({ pathname }) => {
            if (values.placesEnabled) {
                actions.syncToPath(pathname)
            }
        },
        syncToPath: ({ pathname }) => {
            const routePane = railPaneForPath(pathname, values.featureFlags)
            if (routePane === 'settings') {
                actions.setLegacyPane('settings')
                return
            }
            if (values.legacyPane === 'settings') {
                actions.setLegacyPane(null)
            }
            if (values.legacyPane || (values.activePlace && placeMatchStrength(values.activePlace, pathname) >= 0)) {
                return
            }
            let best: { place: TodayPlace; strength: number } | null = null
            for (const place of values.places) {
                const strength = placeMatchStrength(place, pathname)
                if (strength >= 0 && (!best || strength > best.strength)) {
                    best = { place, strength }
                }
            }
            if (best && best.place.id !== values.activePlaceId) {
                actions.setActivePlaceId(best.place.id)
            }
        },
    })),
    afterMount(({ actions }) => {
        actions.syncToPath(router.values.location.pathname)
    }),
])
