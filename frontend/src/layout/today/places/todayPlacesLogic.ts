import { MakeLogicType, actions, afterMount, connect, kea, listeners, path, reducers, selectors } from 'kea'
import { router } from 'kea-router'
import { subscriptions } from 'kea-subscriptions'
import posthog from 'posthog-js'

import { ApiError } from 'lib/api-error'
import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { FeatureFlagsSet, featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { navigateToHref } from 'lib/utils/navigateToHref'
import { teamLogic } from 'scenes/teamLogic'

import type { PhaiViewMode } from '~/layout/ai/aiPanelIds'

import { todayPlacesRetrieve, todayPlacesUpdate } from 'products/today/frontend/generated/api'
import type { PlacesApi } from 'products/today/frontend/generated/api.schemas'

import {
    TodayRailPane,
    TodaySidebarToggleSource,
    railPaneForPath,
    todayNewChatUrl,
    todayShellLogic,
} from '../todayShellLogic'
import { TodayRailDisplay } from '../todayShellSizes'
import { TODAY_USER_PERSIST_OPTIONS } from '../todayUserPersistOptions'
import {
    TodayPlace,
    TodayPlaceItem,
    TodayPlaceItemDraft,
    TodayPlaceLinkTarget,
    CHATS_PLACE,
    defaultPlaces,
    newPlaceId,
    placeContains,
    placeHasLink,
    placeItemLabel,
    placeFromApi,
    placeAvailable,
    placeLinkAvailable,
    placeMatchStrength,
    placeSeedFor,
    placeToApi,
    withBuiltinPlace,
    withId,
} from './todayPlaces'

export type TodayLegacyPane = 'products' | 'settings'

export interface TodayPlaceDragSource {
    placeId: string
    itemId?: string
}

export interface TodayPlaceEditTarget {
    placeId: string
    itemId?: string
}

export interface todayPlacesLogicValues {
    featureFlags: FeatureFlagsSet
    sidebarVisible: boolean
    phoneLayout: boolean
    mobileLayout: boolean
    railDisplay: TodayRailDisplay
    effectivePhaiView: PhaiViewMode
    currentProjectId: number | string
    linkPlaceActive: boolean
    placeMode: boolean
    placesVersion: number | null
    storedPlaces: TodayPlace[] | null
    places: TodayPlace[]
    availablePlaces: TodayPlace[]
    activePlaceId: string
    activePlace: TodayPlace | null
    legacyPane: TodayLegacyPane | null
    placesEnabled: boolean
    editTarget: TodayPlaceEditTarget | null
    editMode: boolean
    collapsed: string[]
    addMenuOpen: boolean
    removableDrag: TodayPlaceDragSource | null
    isCollapsed: (key: string) => boolean
    linkAvailable: (href: string) => boolean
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
    createLinkPlace: (draft: TodayPlaceItemDraft, index?: number) => { draft: TodayPlaceItemDraft; index?: number }
    convertLinkToPlace: (placeId: string) => { placeId: string }
    updatePlace: (placeId: string, patch: Partial<TodayPlace>) => { placeId: string; patch: Partial<TodayPlace> }
    duplicatePlace: (placeId: string) => { placeId: string }
    removePlace: (placeId: string) => { placeId: string }
    toggleBuiltinPlace: (builtin: string) => { builtin: string }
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
    removeItem: (
        placeId: string,
        itemId: string,
        silent?: boolean
    ) => { placeId: string; itemId: string; silent?: boolean }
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
    setAddMenuOpen: (open: boolean) => { open: boolean }
    startRemovableDrag: (source: TodayPlaceDragSource) => { source: TodayPlaceDragSource }
    endRemovableDrag: () => { value: true }
    syncToPath: (pathname: string) => { pathname: string }
    setRailDisplay: (display: TodayRailDisplay) => { display: TodayRailDisplay }
    setPaneSidebarless: (sidebarless: boolean) => { sidebarless: boolean }
    setSidebarOpen: (open: boolean) => { open: boolean }
    setMobileSidebarOpen: (open: boolean) => { open: boolean }
    toggleSidebar: (source: TodaySidebarToggleSource) => { source: TodaySidebarToggleSource }
    showPane: (pane: TodayRailPane) => { pane: TodayRailPane }
    loadPlaces: () => { value: true }
    receivePlaces: (response: PlacesApi) => { response: PlacesApi }
    setPlacesVersion: (version: number) => { version: number }
    savePlaces: () => { value: true }
}

export type todayPlacesLogicType = MakeLogicType<todayPlacesLogicValues, todayPlacesLogicActions>

function replacePlace(places: TodayPlace[], placeId: string, update: (place: TodayPlace) => TodayPlace): TodayPlace[] {
    return places.map((place) => (place.id === placeId ? update(place) : place))
}

function leadEnd(items: TodayPlaceItem[]): number {
    const firstSection = items.findIndex((item) => item.kind === 'section')
    return firstSection < 0 ? items.length : firstSection
}

function insertAt<T>(list: T[], value: T, index?: number): T[] {
    const at = index === undefined ? list.length : Math.max(0, Math.min(index, list.length))
    return [...list.slice(0, at), value, ...list.slice(at)]
}

const MAX_PLACES = 40
const MAX_ITEMS_PER_PLACE = 150

function exceedsPlaceLimits(places: TodayPlace[]): boolean {
    return places.length > MAX_PLACES || places.some((place) => place.items.length > MAX_ITEMS_PER_PLACE)
}

export const todayPlacesLogic = kea<todayPlacesLogicType>([
    path(['layout', 'today', 'places', 'todayPlacesLogic']),
    connect(() => ({
        values: [
            featureFlagLogic,
            ['featureFlags'],
            todayShellLogic,
            ['sidebarVisible', 'phoneLayout', 'mobileLayout', 'railDisplay', 'effectivePhaiView'],
            teamLogic,
            ['currentProjectId'],
        ],
        actions: [
            router,
            ['locationChanged'],
            todayShellLogic,
            [
                'setRailDisplay',
                'setPaneSidebarless',
                'setSidebarOpen',
                'setMobileSidebarOpen',
                'toggleSidebar',
                'showPane',
            ],
        ],
    })),
    actions({
        setPlaces: (places: TodayPlace[], undoLabel?: string) => ({ places, undoLabel }),
        openPlace: (placeId: string) => ({ placeId }),
        setActivePlaceId: (placeId: string) => ({ placeId }),
        openLegacyPane: (pane: TodayLegacyPane) => ({ pane }),
        setLegacyPane: (pane: TodayLegacyPane | null) => ({ pane }),
        createPlace: (draft: TodayPlaceItemDraft | null = null, index?: number) => ({ draft, index }),
        createLinkPlace: (draft: TodayPlaceItemDraft, index?: number) => ({ draft, index }),
        convertLinkToPlace: (placeId: string) => ({ placeId }),
        updatePlace: (placeId: string, patch: Partial<TodayPlace>) => ({ placeId, patch }),
        duplicatePlace: (placeId: string) => ({ placeId }),
        removePlace: (placeId: string) => ({ placeId }),
        toggleBuiltinPlace: (builtin: string) => ({ builtin }),
        movePlace: (placeId: string, toIndex: number) => ({ placeId, toIndex }),
        addItem: (placeId: string, draft: TodayPlaceItemDraft, index?: number) => ({ placeId, draft, index }),
        updateItem: (placeId: string, itemId: string, patch: Partial<TodayPlaceItem>) => ({ placeId, itemId, patch }),
        removeItem: (placeId: string, itemId: string, silent?: boolean) => ({ placeId, itemId, silent }),
        moveItem: (
            fromPlaceId: string,
            itemId: string,
            toPlaceId: string,
            index: number | undefined,
            copy: boolean
        ) => ({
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
        setAddMenuOpen: (open: boolean) => ({ open }),
        startRemovableDrag: (source: TodayPlaceDragSource) => ({ source }),
        endRemovableDrag: true,
        syncToPath: (pathname: string) => ({ pathname }),
        loadPlaces: true,
        receivePlaces: (response: PlacesApi) => ({ response }),
        setPlacesVersion: (version: number) => ({ version }),
        savePlaces: true,
    }),
    reducers({
        storedPlaces: [
            null as TodayPlace[] | null,
            TODAY_USER_PERSIST_OPTIONS,
            {
                setPlaces: (state, { places }) => (exceedsPlaceLimits(places) ? state : places),
                resetPlaces: () => null,
                receivePlaces: (state, { response }) => (response.places ? response.places.map(placeFromApi) : state),
            },
        ],
        placesVersion: [
            null as number | null,
            {
                receivePlaces: (_, { response }) => response.version,
                setPlacesVersion: (_, { version }) => version,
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
        removableDrag: [
            null as TodayPlaceDragSource | null,
            {
                startRemovableDrag: (_, { source }) => source,
                endRemovableDrag: () => null,
            },
        ],
        addMenuOpen: [
            false,
            {
                setAddMenuOpen: (_, { open }) => open,
                setActivePlaceId: () => false,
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
        availablePlaces: [
            (s) => [s.places, s.featureFlags],
            (places: TodayPlace[], featureFlags: FeatureFlagsSet): TodayPlace[] =>
                places.filter((place) => placeAvailable(place, featureFlags)),
        ],
        activePlace: [
            (s) => [s.availablePlaces, s.activePlaceId],
            (places: TodayPlace[], activePlaceId: string): TodayPlace | null =>
                places.find((place) => place.id === activePlaceId) ?? places[0] ?? null,
        ],
        isCollapsed: [(s) => [s.collapsed], (collapsed: string[]) => (key: string) => collapsed.includes(key)],
        linkAvailable: [
            (s) => [s.featureFlags],
            (featureFlags: FeatureFlagsSet) => (href: string) => placeLinkAvailable(href, featureFlags),
        ],
        linkPlaceActive: [
            (s) => [s.placesEnabled, s.phoneLayout, s.legacyPane, s.activePlace],
            (
                placesEnabled: boolean,
                phoneLayout: boolean,
                legacyPane: TodayLegacyPane | null,
                activePlace: TodayPlace | null
            ): boolean => placesEnabled && !phoneLayout && !legacyPane && !!activePlace?.link,
        ],
        placeMode: [
            (s) => [s.placesEnabled, s.phoneLayout, s.legacyPane, s.activePlace],
            (
                placesEnabled: boolean,
                phoneLayout: boolean,
                legacyPane: TodayLegacyPane | null,
                activePlace: TodayPlace | null
            ): boolean => placesEnabled && !phoneLayout && !legacyPane && !!activePlace && !activePlace.link,
        ],
    }),
    subscriptions(({ actions }) => ({
        placesEnabled: (placesEnabled: boolean) => {
            if (placesEnabled) {
                actions.loadPlaces()
            }
        },
        linkPlaceActive: (linkPlaceActive: boolean) => {
            actions.setPaneSidebarless(linkPlaceActive)
        },
    })),
    listeners(({ actions, values, cache }) => ({
        loadPlaces: async (_, breakpoint) => {
            await breakpoint(100)
            if (!values.placesEnabled) {
                return
            }
            if (cache.saving) {
                cache.reloadAfterSave = true
                return
            }
            if (cache.unsaved) {
                actions.savePlaces()
                return
            }
            const editsAtStart = cache.edits ?? 0
            const editedSince = (): boolean => (cache.edits ?? 0) !== editsAtStart || cache.saving || cache.unsaved
            try {
                const response = await todayPlacesRetrieve(String(values.currentProjectId))
                cache.disposables.dispose('placesLoadRetry')
                cache.loadFailures = 0
                if (values.placesVersion !== null) {
                    if (editedSince() || response.version < values.placesVersion) {
                        return
                    }
                    if (response.places) {
                        actions.receivePlaces(response)
                        return
                    }
                    if (response.version !== values.placesVersion) {
                        const installedBeforeReseed = values.placesVersion
                        const reseeded = await todayPlacesUpdate(String(values.currentProjectId), {
                            places: defaultPlaces().map(placeToApi),
                            rail_display: response.rail_display,
                            base_version: response.version,
                        })
                        if (!editedSince() && values.placesVersion !== installedBeforeReseed) {
                            return
                        }
                        if (editedSince()) {
                            cache.serverDisplay = reseeded.rail_display
                            actions.setPlacesVersion(reseeded.version)
                            cache.unsaved = true
                            actions.savePlaces()
                            return
                        }
                        actions.receivePlaces(reseeded)
                        actions.setActivePlaceId('home')
                    }
                    return
                }
                if (response.places) {
                    if (cache.editedBeforeInit) {
                        lemonToast.info('Your saved rail loaded, so the change you made while it loaded was not kept')
                    }
                    cache.editedBeforeInit = false
                    actions.receivePlaces(response)
                    return
                }
                const keepLocal = response.version === 0 || !!cache.editedBeforeInit
                const editsBeforeSeed = cache.edits ?? 0
                const seeded = await todayPlacesUpdate(String(values.currentProjectId), {
                    places: (keepLocal ? values.places : defaultPlaces()).map(placeToApi),
                    rail_display: response.version === 0 ? values.railDisplay : response.rail_display,
                    base_version: response.version,
                })
                cache.editedBeforeInit = false
                if (values.placesVersion !== null && (cache.edits ?? 0) === editsBeforeSeed) {
                    return
                }
                if ((cache.edits ?? 0) !== editsBeforeSeed) {
                    cache.serverDisplay = seeded.rail_display
                    actions.setPlacesVersion(seeded.version)
                    cache.unsaved = true
                    actions.savePlaces()
                    return
                }
                actions.receivePlaces(seeded)
            } catch (error) {
                if (error instanceof ApiError && error.status === 409) {
                    actions.loadPlaces()
                    return
                }
                if (values.placesVersion === null) {
                    cache.loadFailures = (cache.loadFailures ?? 0) + 1
                    const delay = Math.min(60_000, 2_000 * 2 ** (cache.loadFailures - 1))
                    cache.disposables.add(() => {
                        const timer = window.setTimeout(() => actions.loadPlaces(), delay)
                        return () => window.clearTimeout(timer)
                    }, 'placesLoadRetry')
                }
            }
        },
        receivePlaces: ({ response }) => {
            cache.serverDisplay = response.rail_display
            if (response.rail_display !== values.railDisplay) {
                actions.setRailDisplay(response.rail_display)
            }
        },
        setRailDisplay: ({ display }) => {
            if (values.placesVersion !== null && display !== cache.serverDisplay) {
                cache.edits = (cache.edits ?? 0) + 1
                cache.unsaved = true
                actions.savePlaces()
            }
        },
        savePlaces: async (_, breakpoint) => {
            await breakpoint(250)
            if (values.placesVersion === null) {
                return
            }
            if (cache.saving) {
                cache.dirty = true
                return
            }
            cache.saving = true
            try {
                let savedEdits = cache.edits ?? 0
                do {
                    cache.dirty = false
                    savedEdits = cache.edits ?? 0
                    const saved = await todayPlacesUpdate(String(values.currentProjectId), {
                        places: values.places.map(placeToApi),
                        rail_display: values.railDisplay,
                        base_version: values.placesVersion ?? 0,
                    })
                    cache.serverDisplay = saved.rail_display
                    actions.setPlacesVersion(saved.version)
                } while (cache.dirty)
                if ((cache.edits ?? 0) === savedEdits) {
                    cache.unsaved = false
                }
                cache.saveFailures = 0
                cache.disposables.dispose('placesSaveRetry')
            } catch (error) {
                if (error instanceof ApiError && error.status === 409) {
                    cache.unsaved = false
                    cache.saveFailures = 0
                    cache.disposables.dispose('placesSaveRetry')
                    lemonToast.info('Your rail changed somewhere else, so it now shows the latest version')
                    cache.saving = false
                    actions.loadPlaces()
                    return
                }
                cache.unsaved = true
                cache.saveFailures = (cache.saveFailures ?? 0) + 1
                if (cache.saveFailures === 1) {
                    lemonToast.error("Couldn't save your rail. PostHog keeps trying while this tab is open.")
                }
                const delay = Math.min(60_000, 2_000 * 2 ** (cache.saveFailures - 1))
                cache.disposables.add(() => {
                    const timer = window.setTimeout(() => actions.savePlaces(), delay)
                    return () => window.clearTimeout(timer)
                }, 'placesSaveRetry')
            } finally {
                cache.saving = false
            }
            if (cache.reloadAfterSave) {
                cache.reloadAfterSave = false
                actions.loadPlaces()
            }
        },
        setPlaces: ({ places, undoLabel }, _, __, previousState) => {
            if (exceedsPlaceLimits(places)) {
                lemonToast.error(
                    `The rail holds up to ${MAX_PLACES} places, and a place holds up to ${MAX_ITEMS_PER_PLACE} items`
                )
                return
            }
            cache.edits = (cache.edits ?? 0) + 1
            if (values.placesVersion !== null) {
                cache.unsaved = true
            } else {
                cache.editedBeforeInit = true
            }
            actions.savePlaces()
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
            if (place.link) {
                actions.setActivePlaceId(placeId)
                posthog.capture('today place opened', { builtin: null, items: 0, link: true })
                navigateToHref(place.link.href)
                return
            }
            if (values.activePlace?.id === placeId && !values.legacyPane && values.sidebarVisible) {
                actions.toggleSidebar('rail')
                return
            }
            actions.setActivePlaceId(placeId)
            posthog.capture('today place opened', { builtin: place.builtin ?? null, items: place.items.length })
            const home = place.builtin === CHATS_PLACE ? todayNewChatUrl(values.effectivePhaiView) : place.homeHref
            if (home && !placeContains(place, router.values.location.pathname)) {
                router.actions.push(home)
            }
            if (values.mobileLayout) {
                actions.setMobileSidebarOpen(true)
            } else {
                actions.setSidebarOpen(true)
            }
        },
        openLegacyPane: ({ pane }) => {
            if (values.legacyPane === pane && values.sidebarVisible) {
                actions.toggleSidebar('rail')
                return
            }
            actions.setLegacyPane(pane)
            actions.showPane(pane as TodayRailPane)
        },
        createPlace: ({ draft, index }) => {
            if (values.places.length >= MAX_PLACES) {
                lemonToast.error(`The rail holds up to ${MAX_PLACES} places`)
                return
            }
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
            actions.setSidebarOpen(true)
            actions.setEditTarget({ placeId: place.id })
            posthog.capture('today place created', { from_drop: !!draft })
        },
        createLinkPlace: ({ draft, index }) => {
            if (draft.kind !== 'link') {
                actions.createPlace(draft, index)
                return
            }
            const existing = values.places.find(
                (place) => place.link && place.link.href === draft.href && !place.link.type === !draft.type
            )
            if (existing) {
                lemonToast.info(`${existing.name} is already on the rail`)
                return
            }
            const { kind: _, name, icon, ...link } = draft
            const target: TodayPlaceLinkTarget = link
            const place: TodayPlace = {
                id: newPlaceId(),
                name: name || draft.label,
                icon: icon ?? '',
                link: target,
                items: [],
                showPinned: false,
                showRecents: false,
            }
            actions.setPlaces(insertAt(values.places, place, index))
            posthog.capture('today place created', { from_drop: true, link: true })
        },
        convertLinkToPlace: ({ placeId }) => {
            const source = values.places.find((place) => place.id === placeId)
            if (!source?.link) {
                return
            }
            const { link, ...rest } = source
            actions.setPlaces(
                replacePlace(values.places, placeId, () => ({
                    ...rest,
                    icon: source.icon || 'star',
                    items: [withId({ kind: 'link', ...link })],
                    showPinned: true,
                    showRecents: true,
                }))
            )
            actions.setActivePlaceId(placeId)
            actions.setSidebarOpen(true)
        },
        updatePlace: ({ placeId, patch }) => {
            actions.setPlaces(replacePlace(values.places, placeId, (place) => ({ ...place, ...patch })))
        },
        duplicatePlace: ({ placeId }) => {
            if (values.places.length >= MAX_PLACES) {
                lemonToast.error(`The rail holds up to ${MAX_PLACES} places`)
                return
            }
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
        toggleBuiltinPlace: ({ builtin }) => {
            const place = values.places.find((candidate) => candidate.builtin === builtin)
            if (place) {
                actions.removePlace(place.id)
            } else {
                actions.setPlaces(withBuiltinPlace(values.places, builtin))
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
            if (placeHasLink(place, draft)) {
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
            posthog.capture('today place item added', {
                kind: draft.kind,
                record: draft.kind === 'link' && !!draft.type,
            })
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
                actions.setPlaces(
                    replacePlace(values.places, fromPlaceId, (place) => ({
                        ...place,
                        items: insertAt(rest, item, target),
                    }))
                )
                return
            }
            const to = values.places.find((place) => place.id === toPlaceId)
            if (!to) {
                return
            }
            const { id: _, ...draft } = item
            if (placeHasLink(to, draft as TodayPlaceItemDraft)) {
                lemonToast.info(`${placeItemLabel(item)} is already in ${to.name}`)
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
            cache.edits = (cache.edits ?? 0) + 1
            if (values.placesVersion !== null) {
                cache.unsaved = true
            }
            actions.savePlaces()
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
                const wins =
                    !best ||
                    strength > best.strength ||
                    (strength === best.strength && !!place.link && !best.place.link)
                if (strength >= 0 && wins) {
                    best = { place, strength }
                }
            }
            if (best && best.place.id !== values.activePlaceId) {
                actions.setActivePlaceId(best.place.id)
            }
        },
    })),
    afterMount(({ actions, values, cache }) => {
        actions.syncToPath(router.values.location.pathname)
        if (values.placesEnabled) {
            actions.loadPlaces()
        }
        cache.disposables.add(() => {
            const onFocus = (): void => {
                if (document.visibilityState === 'visible') {
                    actions.loadPlaces()
                }
            }
            window.addEventListener('focus', onFocus)
            document.addEventListener('visibilitychange', onFocus)
            return () => {
                window.removeEventListener('focus', onFocus)
                document.removeEventListener('visibilitychange', onFocus)
            }
        }, 'placesRefresh')
    }),
])
