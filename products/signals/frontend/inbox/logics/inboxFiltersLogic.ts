import { MakeLogicType, actions, afterMount, connect, kea, listeners, path, reducers, selectors } from 'kea'
import { loaders } from 'kea-loaders'
import { actionToUrl, combineUrl, router, urlToAction } from 'kea-router'
import { subscriptions } from 'kea-subscriptions'

import api from 'lib/api'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import type { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'
import { isUUIDLike } from 'lib/utils/guards'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import type { UserType } from '~/types'

import { captureInboxSpaceFilterChanged } from '../../spaces/reports/spaceReportsAnalytics'
import { isSelfDrivingSpacesEnabled } from '../../spaces/selfDrivingSpaces'
import { isSpaceId, type SpaceId } from '../../spaces/spaceTypes'
import {
    INBOX_CREATED_WINDOW_OPTIONS,
    INBOX_MODEL_SORT_OPTIONS,
    INBOX_PRIORITY_OPTIONS,
    INBOX_SORT_OPTIONS,
    INBOX_SOURCE_OPTIONS,
    isMergeKeySortField,
    isRankingSortField,
} from '../filterOptions'
import { captureInboxQueryChanged, InboxQueryChange } from '../inboxAnalytics'
import { parseTeammateInboxScope } from '../inboxMembership'
import {
    INBOX_REPORT_SECTION_KEYS,
    INBOX_SCOPE_ENTIRE_PROJECT,
    INBOX_SCOPE_FOR_YOU,
    INBOX_SCOPE_NEEDS_YOU,
    INBOX_STAFF_ONLY_REPORT_SECTION_KEYS,
    INBOX_TAB_KEYS,
    InboxReportSectionKey,
    InboxScope,
    SignalReportPriority,
    SignalSourceProduct,
} from '../types'
import { isSelfDrivingQuillUi } from '../utils/selfDrivingQuillUi'

/** A teammate who can be scoped to / suggested as a reviewer. Matches the `available_reviewers` API row. */
export interface InboxReviewerOption {
    user_uuid: string
    name: string
    email: string
}

export type InboxRankingSortField = 'ranking_open' | 'ranking_action' | 'ranking_fix'
export type InboxSortField = 'recommended' | 'priority' | 'created_at' | 'updated_at' | InboxRankingSortField
export type InboxSortDirection = 'asc' | 'desc'
/** Preset for the created-in window filter. Null means any time. */
export type InboxCreatedWindow = '24h' | '3d' | '7d' | '14d'

/**
 * One choice in the Source filter. The API combines `source_product` and `scout` as AND, so one
 * choice sets one of the two and clears the other.
 */
export interface InboxSourceSelection {
    kind: 'source_product' | 'scout'
    /** The raw `source_product` value, or the exact scout `skill_name`. */
    value: string
}

/** The window a model sort picks when none is set: the ranking sweep only scores reports from the last 7 days. */
const MODEL_SORT_DEFAULT_WINDOW: InboxCreatedWindow = '7d'

const DEFAULT_SORT_FIELD: InboxSortField = 'recommended'
const DEFAULT_SORT_DIRECTION: InboxSortDirection = 'asc'

/** Whether a stored sort is the old default, which a user who never picked a sort gets moved off. */
function isLegacyDefaultSort(field: InboxSortField, direction: InboxSortDirection): boolean {
    return field === 'priority' && direction === 'asc'
}

/**
 * The states selected by default: the two that hold open work. The closed states (Resolved,
 * Dismissed) stay one checkbox away so the fresh inbox leads with what needs a person.
 */
export const DEFAULT_STATE_FILTER: InboxReportSectionKey[] = ['monitoring', 'needs-decision']

/**
 * URL value for an explicitly empty selection (every state). An absent `state` param means the
 * default selection, so the empty selection needs its own encoding; without it, the URL rewrite
 * after unchecking the last state would immediately hydrate the default back.
 */
const STATE_PARAM_ALL = 'all'

/** Whether a state selection is exactly the default, in any order. */
export function isDefaultStateFilter(stateFilter: InboxReportSectionKey[]): boolean {
    return sameSet(stateFilter, DEFAULT_STATE_FILTER)
}

// Query-param keys that mirror the filter state so a view can be shared via URL.
const FILTER_URL_KEYS = ['scope', 'source', 'scout', 'tags', 'priority', 'state', 'sort', 'search', 'created'] as const
const SPACE_ID_URL_KEY = 'space_id'

// The list API rejects a request with more tags than a report can carry (`SignalReport.MAX_TAGS`).
export const INBOX_TAG_FILTER_MAX = 10

// Every product the backend knows, because the Source filter offers each configured product and not
// only the products with a toolbar entry.
const VALID_SOURCE_VALUES = new Set<string>([
    ...Object.values(SignalSourceProduct),
    ...INBOX_SOURCE_OPTIONS.map((o) => o.value),
])
const VALID_PRIORITIES = new Set<string>(INBOX_PRIORITY_OPTIONS)
const VALID_STATE_VALUES = new Set<string>(INBOX_REPORT_SECTION_KEYS)
// Only the field/direction combinations the Sort control actually offers — validating the field and
// direction independently would accept keys like `priority:desc` that have no matching UI option.
const VALID_SORT_KEYS = new Set(INBOX_SORT_OPTIONS.map((o) => `${o.field}:${o.direction}`))
const VALID_MODEL_SORT_KEYS = new Set(INBOX_MODEL_SORT_OPTIONS.map((o) => `${o.field}:${o.direction}`))
const VALID_CREATED_WINDOWS = new Set<string>(INBOX_CREATED_WINDOW_OPTIONS.map((o) => o.value))

// Old sort field names that URLs and local storage can still hold, so a stored sort does not fall back to the default.
const RENAMED_SORT_FIELDS: Record<string, InboxSortField> = { ranking_fixed: 'ranking_fix' }

function currentSortField(field: string): InboxSortField {
    return RENAMED_SORT_FIELDS[field] ?? (field as InboxSortField)
}

/** The filters and sorts behind a flag that the current user can use. */
interface FlaggedFilterAvailability {
    modelSortAvailable?: boolean
    spaceFilterAvailable?: boolean
}

function isOfferedSortKey(key: string, { modelSortAvailable = false }: FlaggedFilterAvailability): boolean {
    return VALID_SORT_KEYS.has(key) || (modelSortAvailable && VALID_MODEL_SORT_KEYS.has(key))
}

function isOfferedSort(
    field: InboxSortField,
    direction: InboxSortDirection,
    availability: FlaggedFilterAvailability
): boolean {
    return isOfferedSortKey(`${field}:${direction}`, availability)
}

export interface InboxFilterState {
    scope: InboxScope
    sourceProductFilter: string[]
    scoutFilter: string[]
    tagFilter: string[]
    priorityFilter: SignalReportPriority[]
    stateFilter: InboxReportSectionKey[]
    sortField: InboxSortField
    sortDirection: InboxSortDirection
    searchQuery: string
    createdWindow: InboxCreatedWindow | null
    spaceId?: SpaceId | null
}

function parseScopeParam(raw: unknown): InboxScope {
    if (typeof raw === 'string') {
        if (raw === 'entire-project' || raw === 'needs-you' || raw === 'claimed-by-you') {
            return raw
        }
        // Validate the teammate id so a malformed shared link falls back to the default scope
        // instead of forwarding junk to the report-list API as a reviewer UUID.
        if (raw.startsWith('teammate:') && isUUIDLike(raw.slice('teammate:'.length))) {
            return raw as InboxScope
        }
    }
    return INBOX_SCOPE_FOR_YOU
}

function parseListParam(raw: unknown, valid: Set<string>): string[] {
    if (typeof raw !== 'string' || raw.length === 0) {
        return []
    }
    return raw.split(',').filter((v) => valid.has(v))
}

/**
 * Decode the `state` param: the sentinel means every state, an explicit list is validated, and
 * anything else (absent, or nothing but unknown values) falls back to the default selection.
 */
function parseStateParam(raw: unknown): InboxReportSectionKey[] {
    if (raw === STATE_PARAM_ALL) {
        return []
    }
    const parsed = parseListParam(raw, VALID_STATE_VALUES) as InboxReportSectionKey[]
    return parsed.length > 0 ? parsed : DEFAULT_STATE_FILTER
}

// Scout skill names and report tags are team-specific and dynamic, so there is no static valid set
// to check a shared link against. Accept any non-empty comma-separated slugs, because an unknown value
// matches no reports server-side.
function parseSlugListParam(raw: unknown): string[] {
    if (typeof raw !== 'string' || raw.length === 0) {
        return []
    }
    return raw
        .split(',')
        .map((v) => v.trim())
        .filter((v) => v.length > 0)
}

/**
 * Decode the filter query params into filter state, ignoring unknown/invalid values and falling back to defaults.
 * A flagged sort in a link opened by a user who cannot use it falls back to the default sort.
 */
export function parseFilterSearchParams(
    searchParams: Record<string, any>,
    availability: FlaggedFilterAvailability = {}
): InboxFilterState {
    let sortField = DEFAULT_SORT_FIELD
    let sortDirection = DEFAULT_SORT_DIRECTION
    if (typeof searchParams.sort === 'string') {
        const [rawField, direction] = searchParams.sort.split(':')
        const field = currentSortField(rawField)
        if (isOfferedSortKey(`${field}:${direction}`, availability)) {
            sortField = field
            sortDirection = direction as InboxSortDirection
        }
    }
    return {
        scope: parseScopeParam(searchParams.scope),
        sourceProductFilter: parseListParam(searchParams.source, VALID_SOURCE_VALUES),
        scoutFilter: parseSlugListParam(searchParams.scout),
        tagFilter: [...new Set(parseSlugListParam(searchParams.tags))].slice(0, INBOX_TAG_FILTER_MAX),
        priorityFilter: parseListParam(searchParams.priority, VALID_PRIORITIES) as SignalReportPriority[],
        stateFilter: parseStateParam(searchParams.state),
        sortField,
        sortDirection,
        searchQuery: typeof searchParams.search === 'string' ? searchParams.search : '',
        createdWindow: VALID_CREATED_WINDOWS.has(searchParams.created)
            ? (searchParams.created as InboxCreatedWindow)
            : null,
        spaceId:
            availability.spaceFilterAvailable && isSpaceId(searchParams[SPACE_ID_URL_KEY])
                ? searchParams[SPACE_ID_URL_KEY]
                : null,
    }
}

/**
 * The inbox page tab the filters apply to, for the `tab` analytics property: the tab segment from
 * the URL (`reports`, `scouts`, or `settings`), or null off a tab route (the scout panels, or a
 * bare `/inbox`). The Reports tab is one flat list with no sub-view, so it reports `reports` and stays consistent with the `tab` that
 * `captureInboxViewed` sends for the same visit. Read from the router rather than connected from
 * `inboxSceneLogic`, which already connects this logic, because the reverse edge would be a cycle.
 */
function currentInboxTab(): string | null {
    const segments = router.values.location.pathname.split('/').filter(Boolean)
    const inboxIndex = segments.indexOf('inbox')
    const candidate = inboxIndex === -1 ? undefined : segments[inboxIndex + 1]
    if (!candidate || !(INBOX_TAB_KEYS as string[]).includes(candidate)) {
        return null
    }
    return candidate
}

function sameSet(a: string[], b: string[]): boolean {
    return a.length === b.length && [...a].sort().join(',') === [...b].sort().join(',')
}

function applySpaceSearchParam(
    params: Record<string, string>,
    spaceId: SpaceId | null | undefined,
    spaceFilterAvailable: boolean | undefined
): void {
    const spaceAllowed = spaceFilterAvailable ?? true
    if (spaceAllowed && spaceId && isSpaceId(spaceId)) {
        params[SPACE_ID_URL_KEY] = spaceId
    }
}

function hasFilterUrlParams(searchParams: Record<string, any>, spaceFilterAvailable: boolean): boolean {
    return (
        FILTER_URL_KEYS.some((key) => key in searchParams) || (spaceFilterAvailable && SPACE_ID_URL_KEY in searchParams)
    )
}

function haveFilterListsChanged(values: InboxFilterState, parsed: InboxFilterState): boolean {
    return (
        !sameSet(values.sourceProductFilter, parsed.sourceProductFilter) ||
        !sameSet(values.scoutFilter, parsed.scoutFilter) ||
        !sameSet(values.tagFilter, parsed.tagFilter) ||
        !sameSet(values.priorityFilter, parsed.priorityFilter) ||
        !sameSet(values.stateFilter, parsed.stateFilter)
    )
}

function haveFilterScalarsChanged(
    values: InboxFilterState & { spaceFilterAvailable: boolean },
    parsed: InboxFilterState
): boolean {
    return (
        values.scope !== parsed.scope ||
        values.sortField !== parsed.sortField ||
        values.sortDirection !== parsed.sortDirection ||
        values.searchQuery !== parsed.searchQuery ||
        values.createdWindow !== parsed.createdWindow ||
        (values.spaceFilterAvailable && (values.spaceId ?? null) !== parsed.spaceId)
    )
}

function hasFilterStateChanged(
    values: InboxFilterState & { spaceFilterAvailable: boolean },
    parsed: InboxFilterState
): boolean {
    return haveFilterScalarsChanged(values, parsed) || haveFilterListsChanged(values, parsed)
}

/** Build the query params that mirror the current (non-default) filter state. Defaults are omitted so a shared URL stays clean. */
export function filterSearchParams(
    values: InboxFilterState,
    availability: { spaceFilterAvailable?: boolean } = {}
): Record<string, string> {
    const params: Record<string, string> = {}
    if (values.scope !== INBOX_SCOPE_FOR_YOU) {
        params.scope = values.scope
    }
    if (values.sourceProductFilter.length > 0) {
        params.source = values.sourceProductFilter.join(',')
    }
    if (values.scoutFilter.length > 0) {
        params.scout = values.scoutFilter.join(',')
    }
    if (values.tagFilter.length > 0) {
        params.tags = values.tagFilter.join(',')
    }
    if (values.priorityFilter.length > 0) {
        params.priority = values.priorityFilter.join(',')
    }
    if (values.stateFilter.length === 0) {
        params.state = STATE_PARAM_ALL
    } else if (!isDefaultStateFilter(values.stateFilter)) {
        params.state = values.stateFilter.join(',')
    }
    if (values.sortField !== DEFAULT_SORT_FIELD || values.sortDirection !== DEFAULT_SORT_DIRECTION) {
        params.sort = `${values.sortField}:${values.sortDirection}`
    }
    if (values.searchQuery.trim().length > 0) {
        params.search = values.searchQuery
    }
    if (values.createdWindow) {
        params.created = values.createdWindow
    }
    applySpaceSearchParam(params, values.spaceId, availability.spaceFilterAvailable)
    return params
}

/**
 * The Reports list with the Tags filter set to one tag. The other filters stay as they are, and the
 * tag replaces any selection, so the list always filters on it, even when the selection was full.
 */
export function inboxReportsUrlForTag(values: InboxFilterState, tag: string): string {
    return combineUrl(urls.inbox('reports'), filterSearchParams({ ...values, tagFilter: [tag] })).url
}

/**
 * Build the state-mirroring inbox URL for the current pathname: keep any non-filter query params,
 * drop stale filter keys, then write the current non-default filter state back on. `replace: true`
 * keeps filter toggles out of the browser history.
 */
function currentUrlWithFilters(
    values: InboxFilterState,
    availability: { spaceFilterAvailable?: boolean } = {}
): [string, Record<string, any>, any, { replace: boolean }] {
    const searchParams = { ...router.values.searchParams }
    for (const key of FILTER_URL_KEYS) {
        delete searchParams[key]
    }
    if (availability.spaceFilterAvailable) {
        delete searchParams[SPACE_ID_URL_KEY]
    }
    Object.assign(searchParams, filterSearchParams(values, availability))
    return [router.values.location.pathname, searchParams, router.values.hashParams, { replace: true }]
}

/**
 * Build the `ordering` query param. The list is a flat list (no status section
 * headers), so the toolbar-selected field must lead — otherwise an explicit sort
 * like "Newest first" only reorders reports *within* each status bucket and the
 * genuinely newest reports never reach the top:
 * 1. Toolbar-selected field (priority, updated_at, created_at) with direction
 * 2. Status rank (semantic server-side rank) as a secondary key, so reports tied
 *    on the selected field surface in pipeline-status order
 * 3. `-updated_at` as a final recency tiebreak (skipped when the selected field
 *    is already `updated_at`).
 *
 * Reviewer scope is NOT an ordering tiebreak. A `-is_suggested_reviewer` sort
 * floats the current user's own reports to the top of the single loaded page,
 * which starves the "Entire project" scope of genuinely project-wide reports
 * once the list exceeds one page. Scope is applied separately (client-side here),
 * matching desktop fix #2699.
 */
export function buildSignalReportListOrdering(field: InboxSortField, direction: InboxSortDirection): string {
    const fieldKey = direction === 'desc' ? `-${field}` : field
    return field === 'updated_at' ? `${fieldKey},status` : `${fieldKey},status,-updated_at`
}

const MIN_TRIGRAM_SEARCH_LENGTH = 3

export function appliedInboxSearch(searchQuery: string): string | undefined {
    const search = searchQuery.trim()
    return search.length >= MIN_TRIGRAM_SEARCH_LENGTH ? search : undefined
}

/**
 * The sort params for the list request. Recommended is a server preset that resolves to a ranker per
 * user, so it goes out as `sort` with no `ordering`, because `ordering` overrides the preset.
 */
export function buildSignalReportListSortParams(
    field: InboxSortField,
    direction: InboxSortDirection
): { ordering?: string; sort?: string } {
    return isMergeKeySortField(field) ? { sort: field } : { ordering: buildSignalReportListOrdering(field, direction) }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface inboxFiltersLogicValues {
    featureFlags: FeatureFlagsSet // featureFlagLogic
    receivedFeatureFlags: boolean // featureFlagLogic
    currentTeamId: number | null // teamLogic
    user: UserType | null // userLogic
    activeCreatedWindow: InboxCreatedWindow | null
    activeScope: InboxScope
    activeScoutFilter: string[]
    activeSortDirection: InboxSortDirection
    activeSortField: InboxSortField
    activeSourceProductFilter: string[]
    activeSpaceId: SpaceId | null
    activeTagFilter: string[]
    allReportsByDefault: boolean
    availableReviewers: InboxReviewerOption[]
    availableReviewersLoading: boolean
    createdWindow: InboxCreatedWindow | null
    filterState: InboxFilterState
    hasActiveFilters: boolean
    hasUserChosenScope: boolean
    hasUserChosenSort: boolean
    isScopedToMe: boolean
    knownTeammate: {
        label: string
        uuid: string
    } | null
    modelSortAvailable: boolean
    needsYouScopeAvailable: boolean
    nonDefaultReportFilterCount: number
    priorityFilter: SignalReportPriority[]
    scope: InboxScope
    scoutFilter: string[]
    searchQuery: string
    sortDirection: InboxSortDirection
    sortField: InboxSortField
    sourceFilterAvailable: boolean
    sourceProductFilter: string[]
    spaceFilterAvailable: boolean
    spaceId: SpaceId | null
    stateFilter: (
        | 'closed'
        | 'dismissed'
        | 'held-back'
        | 'monitoring'
        | 'needs-decision'
        | 'not-actionable'
        | 'outcome-monitoring'
        | 'resolved'
    )[]
    tagFilter: string[]
    tagFilterAvailable: boolean
    timeWindowAvailable: boolean
    visibleStateFilter: InboxReportSectionKey[]
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface inboxFiltersLogicActions {
    applyDefaultCreatedWindow: (createdWindow: InboxCreatedWindow) => {
        createdWindow: InboxCreatedWindow
    }
    applyDefaultScope: (scope: InboxScope) => {
        scope: InboxScope
    }
    clearFilters: () => {
        value: true
    }
    clearScoutFilter: () => {
        value: true
    }
    loadAvailableReviewers: ({ query }?: { query?: string }) => {
        query?: string
    }
    loadAvailableReviewersFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadAvailableReviewersSuccess: (
        availableReviewers: {
            email: string
            name: string
            user_uuid: string
        }[],
        payload?: {
            query?: string
        }
    ) => {
        availableReviewers: {
            email: string
            name: string
            user_uuid: string
        }[]
        payload?: {
            query?: string
        }
    }
    migrateLegacyDefaultSort: () => {
        value: true
    }
    needsYouScopeAvailabilityChanged: () => {
        value: true
    }
    resetUnavailableSort: () => {
        value: true
    }
    searchAvailableReviewers: (query: string) => {
        query: string
    }
    setCreatedWindow: (createdWindow: InboxCreatedWindow | null) => {
        createdWindow: InboxCreatedWindow | null
    }
    setFilters: (filters: InboxFilterState) => {
        filters: InboxFilterState
    }
    setKnownTeammate: (
        uuid: string,
        label: string
    ) => {
        label: string
        uuid: string
    }
    setPriorityFilter: (priorities: SignalReportPriority[]) => {
        priorities: SignalReportPriority[]
    }
    setScope: (scope: InboxScope) => {
        scope: InboxScope
    }
    setSearchQuery: (searchQuery: string) => {
        searchQuery: string
    }
    setSort: (
        field: InboxSortField,
        direction: InboxSortDirection
    ) => {
        direction: InboxSortDirection
        field: InboxSortField
    }
    setSourceFilter: (selection: InboxSourceSelection | null) => {
        selection: InboxSourceSelection | null
    }
    setSpaceId: (spaceId: SpaceId | null) => {
        spaceId: string | null
    }
    setTagFilter: (tags: string[]) => {
        tags: string[]
    }
    sourceFilterAvailabilityChanged: () => {
        value: true
    }
    spaceFilterAvailabilityChanged: () => {
        value: true
    }
    tagFilterAvailabilityChanged: () => {
        value: true
    }
    togglePriority: (priority: SignalReportPriority) => {
        priority: SignalReportPriority
    }
    toggleScout: (scout: string) => {
        scout: string
    }
    toggleSourceProduct: (source: string) => {
        source: string
    }
    toggleState: (state: InboxReportSectionKey) => {
        state:
            | 'closed'
            | 'dismissed'
            | 'held-back'
            | 'monitoring'
            | 'needs-decision'
            | 'not-actionable'
            | 'outcome-monitoring'
            | 'resolved'
    }
    toggleTag: (tag: string) => {
        tag: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface inboxFiltersLogicMeta {
    __keaTypeGenInternalSelectorTypes: {
        filterState: (
            scope: InboxScope,
            sourceProductFilter: string[],
            scoutFilter: string[],
            tagFilter: string[],
            priorityFilter: SignalReportPriority[],
            stateFilter: (
                | 'closed'
                | 'dismissed'
                | 'held-back'
                | 'monitoring'
                | 'needs-decision'
                | 'not-actionable'
                | 'outcome-monitoring'
                | 'resolved'
            )[],
            sortField: InboxSortField,
            sortDirection: InboxSortDirection,
            searchQuery: string,
            createdWindow: InboxCreatedWindow | null,
            activeSpaceId: string | null
        ) => InboxFilterState
        hasActiveFilters: (
            searchQuery: string,
            activeSourceProductFilter: string[],
            activeScoutFilter: string[],
            activeTagFilter: string[],
            priorityFilter: SignalReportPriority[],
            activeCreatedWindow: InboxCreatedWindow | null,
            activeSpaceId: string | null
        ) => boolean
        isScopedToMe: (activeScope: InboxScope, user: UserType | null) => boolean
        needsYouScopeAvailable: (featureFlags: FeatureFlagsSet) => boolean
        activeScope: (scope: InboxScope, needsYouScopeAvailable: boolean) => InboxScope
        modelSortAvailable: (featureFlags: FeatureFlagsSet) => boolean
        activeSortField: (
            sortField: InboxSortField,
            sortDirection: InboxSortDirection,
            modelSortAvailable: boolean
        ) => InboxSortField
        activeSortDirection: (
            sortField: InboxSortField,
            sortDirection: InboxSortDirection,
            modelSortAvailable: boolean
        ) => InboxSortDirection
        allReportsByDefault: (featureFlags: FeatureFlagsSet) => boolean
        timeWindowAvailable: (featureFlags: FeatureFlagsSet) => boolean
        activeCreatedWindow: (
            createdWindow: InboxCreatedWindow | null,
            timeWindowAvailable: boolean
        ) => InboxCreatedWindow | null
        sourceFilterAvailable: (featureFlags: FeatureFlagsSet) => boolean
        activeSourceProductFilter: (sourceProductFilter: string[], sourceFilterAvailable: boolean) => string[]
        activeScoutFilter: (scoutFilter: string[], sourceFilterAvailable: boolean) => string[]
        tagFilterAvailable: (featureFlags: FeatureFlagsSet) => boolean
        activeTagFilter: (tagFilter: string[], tagFilterAvailable: boolean) => string[]
        spaceFilterAvailable: (
            featureFlags: FeatureFlagsSet,
            receivedFeatureFlags: boolean,
            currentTeamId: number | null
        ) => boolean
        activeSpaceId: (spaceId: string | null, spaceFilterAvailable: boolean) => SpaceId | null
        visibleStateFilter: (
            stateFilter: (
                | 'closed'
                | 'dismissed'
                | 'held-back'
                | 'monitoring'
                | 'needs-decision'
                | 'not-actionable'
                | 'outcome-monitoring'
                | 'resolved'
            )[],
            user: UserType | null
        ) => InboxReportSectionKey[]
        nonDefaultReportFilterCount: (
            visibleStateFilter: (
                | 'closed'
                | 'dismissed'
                | 'held-back'
                | 'monitoring'
                | 'needs-decision'
                | 'not-actionable'
                | 'outcome-monitoring'
                | 'resolved'
            )[],
            priorityFilter: SignalReportPriority[],
            activeCreatedWindow: InboxCreatedWindow | null,
            activeSortField: InboxSortField,
            activeSourceProductFilter: string[],
            activeScoutFilter: string[],
            activeTagFilter: string[],
            activeSpaceId: string | null
        ) => number
    }
}

export type inboxFiltersLogicType = MakeLogicType<
    inboxFiltersLogicValues,
    inboxFiltersLogicActions,
    Record<string, any>,
    inboxFiltersLogicMeta
>

/**
 * Persisted inbox filter state. Mirrors desktop's zustand stores:
 * - `inboxReviewerScopeStore` → `scope` (persisted, default "for-you")
 * - `inboxSignalsFilterStore` v2 → `sortField`/`sortDirection` (default recommended/asc here),
 *   `sourceProductFilter`, `priorityFilter` (all persisted). `searchQuery` is NOT
 *   persisted on desktop, so it isn't here either.
 *
 * Filter state (scope, source, priority, sort) is also mirrored to the URL query
 * string so a specific view can be shared via a link. The URL is authoritative on
 * load whenever any filter param is present; a bare `/inbox` falls back to the
 * persisted state (and is then reflected back into the URL so it stays shareable).
 *
 * The central `inboxSceneLogic` connects these values, maps them to list-API
 * params (`source_product`, `priority`, `ordering`), and reloads on change.
 */
export const inboxFiltersLogic = kea<inboxFiltersLogicType>([
    path(['scenes', 'inbox', 'logics', 'inboxFiltersLogic']),

    connect(() => ({
        values: [
            featureFlagLogic,
            ['featureFlags', 'receivedFeatureFlags'],
            userLogic,
            ['user'],
            teamLogic,
            ['currentTeamId'],
        ],
    })),

    actions({
        setScope: (scope: InboxScope) => ({ scope }),
        setKnownTeammate: (uuid: string, label: string) => ({ uuid, label }),
        // Auto-select a default scope (e.g. Entire project when the user has no assigned reports)
        // without marking it as an explicit user choice, so a later real choice still wins and persists.
        applyDefaultScope: (scope: InboxScope) => ({ scope }),
        setSearchQuery: (searchQuery: string) => ({ searchQuery }),
        setSort: (field: InboxSortField, direction: InboxSortDirection) => ({ field, direction }),
        // Moves a user still on the old Priority first default, or on the retired Personalized sort, to
        // Recommended. Not a user choice, so it is not a query change and does not rewrite the URL.
        migrateLegacyDefaultSort: true,
        // Resets a stored model sort the user can no longer use, so the lists reload in the default order.
        resetUnavailableSort: true,
        setCreatedWindow: (createdWindow: InboxCreatedWindow | null) => ({ createdWindow }),
        // Set by a model sort, not by the user, so it is not a query change of its own.
        applyDefaultCreatedWindow: (createdWindow: InboxCreatedWindow) => ({ createdWindow }),
        toggleSourceProduct: (source: string) => ({ source }),
        toggleScout: (scout: string) => ({ scout }),
        clearScoutFilter: true,
        // Replace the source and scout selection in one step. Null clears both.
        setSourceFilter: (selection: InboxSourceSelection | null) => ({ selection }),
        // Fires when the Source filter flag changes while a stored selection exists, so the lists
        // reload with or without that selection.
        sourceFilterAvailabilityChanged: true,
        // A chip toggles one tag; the Tags menu replaces the whole selection.
        toggleTag: (tag: string) => ({ tag }),
        setTagFilter: (tags: string[]) => ({ tags }),
        // Like `sourceFilterAvailabilityChanged`, for the Tags filter flag.
        tagFilterAvailabilityChanged: true,
        setSpaceId: (spaceId: SpaceId | null) => ({ spaceId }),
        spaceFilterAvailabilityChanged: true,
        // Fires when the Needs you flag changes while the Needs you scope is stored, so the lists
        // reload with the scope they now apply.
        needsYouScopeAvailabilityChanged: true,
        togglePriority: (priority: SignalReportPriority) => ({ priority }),
        // The report states (Needs decision, Review and merge, …) shown in the flat Reports list.
        // Multi-select: the open-work states are selected by default (DEFAULT_STATE_FILTER), and an
        // empty selection means every state the user can see.
        toggleState: (state: InboxReportSectionKey) => ({ state }),
        // Replace the whole selection. The priority control is a single select, but the state
        // stays a list so a shared link carrying several priorities still filters by all of them.
        setPriorityFilter: (priorities: SignalReportPriority[]) => ({ priorities }),
        // Atomically apply a full filter set. Used when hydrating from a shared URL so the whole view
        // is restored in one action — one list refresh, no fan-out race between partial states.
        setFilters: (filters: InboxFilterState) => ({ filters }),
        clearFilters: true,
        // Debounced server-side org-member search for the scope (teammate) picker.
        searchAvailableReviewers: (query: string) => ({ query }),
    }),

    loaders({
        // Shared, project-wide reviewer roster used by the scope picker. Filtered server-side via
        // `query` (backend ranks + caps at 100) so the picker isn't limited to the alphabetical first page.
        availableReviewers: [
            [] as InboxReviewerOption[],
            {
                loadAvailableReviewers: async ({ query }: { query?: string } = {}, breakpoint) => {
                    // The api wrapper already returns the typed `{ user_uuid, name, email }[]` array.
                    const reviewers = await api.signalReports.availableReviewers(query)
                    // Discard this result if a newer search superseded it while the request was in
                    // flight, so a slower earlier response cannot overwrite the newer rows.
                    breakpoint()
                    return reviewers
                },
            },
        ],
    }),

    listeners(({ actions, values }) => {
        // Listeners run after reducers, so `values` is already the query the user landed on.
        const captureQueryChange = (change: InboxQueryChange): void =>
            captureInboxQueryChanged({
                change,
                tab: currentInboxTab(),
                scope: values.scope,
                sortField: values.activeSortField,
                sortDirection: values.activeSortDirection,
                sourceProductFilter: values.activeSourceProductFilter,
                scoutFilter: values.activeScoutFilter,
                tagFilter: values.activeTagFilter,
                priorityFilter: values.priorityFilter,
                stateFilter: values.stateFilter,
                searchQuery: values.searchQuery,
                hasActiveFilters: values.hasActiveFilters,
                createdWindow: values.activeCreatedWindow,
            })

        const rememberSelectedTeammate = (): void => {
            const uuid = parseTeammateInboxScope(values.scope)
            const reviewer = values.availableReviewers.find((reviewer) => reviewer.user_uuid === uuid)
            if (uuid && reviewer) {
                actions.setKnownTeammate(uuid, reviewer.name || reviewer.email)
            }
        }

        return {
            loadAvailableReviewersSuccess: rememberSelectedTeammate,
            searchAvailableReviewers: async ({ query }, breakpoint) => {
                await breakpoint(300)
                actions.loadAvailableReviewers({ query: query.trim() || undefined })
            },
            // `applyDefaultScope` is deliberately absent — it's the empty-inbox auto-default, not a
            // user choice, and counting it as engagement is exactly the inflation we're trying to avoid.
            setScope: () => {
                rememberSelectedTeammate()
                captureQueryChange('scope')
            },
            setSort: ({ field }) => {
                if (isRankingSortField(field) && values.timeWindowAvailable && values.createdWindow === null) {
                    actions.applyDefaultCreatedWindow(MODEL_SORT_DEFAULT_WINDOW)
                }
                captureQueryChange('sort')
            },
            setCreatedWindow: () => captureQueryChange('created_window'),
            toggleSourceProduct: () => captureQueryChange('source_product'),
            toggleScout: () => captureQueryChange('scout'),
            clearScoutFilter: () => captureQueryChange('scout'),
            setSourceFilter: ({ selection }) =>
                captureQueryChange(selection?.kind === 'scout' ? 'scout' : 'source_product'),
            toggleTag: () => captureQueryChange('tags'),
            setTagFilter: () => captureQueryChange('tags'),
            setSpaceId: ({ spaceId }) => {
                if (values.spaceFilterAvailable) {
                    captureInboxSpaceFilterChanged(spaceId)
                }
            },
            togglePriority: () => captureQueryChange('priority'),
            setPriorityFilter: () => captureQueryChange('priority'),
            toggleState: () => captureQueryChange('state'),
            clearFilters: () => {
                // Under a ranking sort the default is the sort's own window, not "any time".
                if (isRankingSortField(values.activeSortField) && values.timeWindowAvailable) {
                    actions.applyDefaultCreatedWindow(MODEL_SORT_DEFAULT_WINDOW)
                }
                captureQueryChange('clear')
            },
            setFilters: () => {
                rememberSelectedTeammate()
                captureQueryChange('url')
            },
            // The search box fires per keystroke; settle first so a typed phrase is one event.
            setSearchQuery: async (_, breakpoint) => {
                await breakpoint(600)
                captureQueryChange('search')
            },
        }
    }),

    reducers({
        // Keep the selected label when a search removes its row from the returned roster.
        knownTeammate: [
            null as { uuid: string; label: string } | null,
            { setKnownTeammate: (_, { uuid, label }) => ({ uuid, label }) },
        ],
        scope: [
            INBOX_SCOPE_FOR_YOU as InboxScope,
            { persist: true },
            {
                setScope: (_, { scope }) => scope,
                applyDefaultScope: (_, { scope }) => scope,
                setFilters: (_, { filters }) => filters.scope,
            },
        ],
        // Whether the user has explicitly picked a scope. Once true, the empty-inbox auto-default
        // no longer fires, so a deliberate choice of "For you" is respected even with zero reports.
        // A shared link is an explicit choice too, so hydrating from the URL sets it.
        hasUserChosenScope: [
            false,
            { persist: true },
            {
                setScope: () => true,
                setFilters: () => true,
            },
        ],
        // Not persisted – matches desktop (searchQuery is excluded from `partialize`). It is mirrored to
        // the URL though, so a shared link reproduces the search too and hydration can reset it.
        searchQuery: [
            '',
            {
                setSearchQuery: (_, { searchQuery }) => searchQuery,
                setFilters: (_, { filters }) => filters.searchQuery,
                clearFilters: () => '',
            },
        ],
        sortField: [
            DEFAULT_SORT_FIELD as InboxSortField,
            { persist: true },
            {
                setSort: (_, { field }) => field,
                setFilters: (_, { filters }) => filters.sortField,
                migrateLegacyDefaultSort: () => DEFAULT_SORT_FIELD,
                resetUnavailableSort: () => DEFAULT_SORT_FIELD,
            },
        ],
        sortDirection: [
            DEFAULT_SORT_DIRECTION as InboxSortDirection,
            { persist: true },
            {
                setSort: (_, { direction }) => direction,
                setFilters: (_, { filters }) => filters.sortDirection,
                migrateLegacyDefaultSort: () => DEFAULT_SORT_DIRECTION,
                resetUnavailableSort: () => DEFAULT_SORT_DIRECTION,
            },
        ],
        // Whether the stored sort is a choice: one the user picked, or one a shared link set. Users
        // stored on Priority first from before Recommended existed have no choice recorded, so
        // `migrateLegacyDefaultSort` can tell them apart from users who pick Priority first now.
        hasUserChosenSort: [
            false,
            { persist: true },
            {
                setSort: () => true,
                setFilters: () => true,
            },
        ],
        createdWindow: [
            null as InboxCreatedWindow | null,
            { persist: true },
            {
                setCreatedWindow: (_, { createdWindow }) => createdWindow,
                applyDefaultCreatedWindow: (_, { createdWindow }) => createdWindow,
                setFilters: (_, { filters }) => filters.createdWindow,
                clearFilters: () => null,
            },
        ],
        sourceProductFilter: [
            [] as string[],
            { persist: true },
            {
                toggleSourceProduct: (state, { source }) =>
                    state.includes(source) ? state.filter((s) => s !== source) : [...state, source],
                setSourceFilter: (_, { selection }) => (selection?.kind === 'source_product' ? [selection.value] : []),
                setFilters: (_, { filters }) => filters.sourceProductFilter,
                clearFilters: () => [],
            },
        ],
        // Raw scout skill_name slugs (e.g. "signals-scout-error-tracking") — a sub-filter of the
        // Scout source, narrowing to reports authored by specific scouts.
        scoutFilter: [
            [] as string[],
            { persist: true },
            {
                toggleScout: (state, { scout }) =>
                    state.includes(scout) ? state.filter((s) => s !== scout) : [...state, scout],
                clearScoutFilter: () => [],
                setSourceFilter: (_, { selection }) => (selection?.kind === 'scout' ? [selection.value] : []),
                setFilters: (_, { filters }) => filters.scoutFilter,
                clearFilters: () => [],
            },
        ],
        // Report tag slugs. A report matches when it carries any of them.
        tagFilter: [
            [] as string[],
            { persist: true },
            {
                toggleTag: (state, { tag }) =>
                    state.includes(tag)
                        ? state.filter((t) => t !== tag)
                        : state.length < INBOX_TAG_FILTER_MAX
                          ? [...state, tag]
                          : state,
                setTagFilter: (_, { tags }) => tags.slice(0, INBOX_TAG_FILTER_MAX),
                setFilters: (_, { filters }) => filters.tagFilter,
                clearFilters: () => [],
            },
        ],
        priorityFilter: [
            [] as SignalReportPriority[],
            { persist: true },
            {
                togglePriority: (state, { priority }) =>
                    state.includes(priority) ? state.filter((p) => p !== priority) : [...state, priority],
                setPriorityFilter: (_, { priorities }) => priorities,
                setFilters: (_, { filters }) => filters.priorityFilter,
                clearFilters: () => [],
            },
        ],
        stateFilter: [
            DEFAULT_STATE_FILTER,
            { persist: true },
            {
                toggleState: (current, { state }) =>
                    current.includes(state) ? current.filter((s) => s !== state) : [...current, state],
                setFilters: (_, { filters }) => filters.stateFilter,
                clearFilters: () => DEFAULT_STATE_FILTER,
            },
        ],
        spaceId: [
            null as SpaceId | null,
            {
                setSpaceId: (_, { spaceId }) => spaceId,
                setFilters: (_, { filters }) => filters.spaceId ?? null,
                spaceFilterAvailabilityChanged: () => null,
                clearFilters: () => null,
            },
        ],
    }),

    selectors({
        filterState: [
            (s) => [
                s.scope,
                s.sourceProductFilter,
                s.scoutFilter,
                s.tagFilter,
                s.priorityFilter,
                s.stateFilter,
                s.sortField,
                s.sortDirection,
                s.searchQuery,
                s.createdWindow,
                s.activeSpaceId,
            ],
            (
                scope: InboxScope,
                sourceProductFilter: string[],
                scoutFilter: string[],
                tagFilter: string[],
                priorityFilter: SignalReportPriority[],
                stateFilter: InboxReportSectionKey[],
                sortField: InboxSortField,
                sortDirection: InboxSortDirection,
                searchQuery: string,
                createdWindow: InboxCreatedWindow | null,
                activeSpaceId: SpaceId | null
            ): InboxFilterState => ({
                scope,
                sourceProductFilter,
                scoutFilter,
                tagFilter,
                priorityFilter,
                stateFilter,
                sortField,
                sortDirection,
                searchQuery,
                createdWindow,
                spaceId: activeSpaceId,
            }),
        ],
        // Whether any server-side list-narrowing filter is active. Scope and sort are excluded: they
        // don't hide reports the way search/source/priority/created window do, and `clearFilters` leaves them
        // untouched. The state filter is also excluded: it only narrows which states the flat
        // Reports list renders (client-side), so the surfaces that need it check
        // `stateFilter` directly.
        hasActiveFilters: [
            (s) => [
                s.searchQuery,
                s.activeSourceProductFilter,
                s.activeScoutFilter,
                s.activeTagFilter,
                s.priorityFilter,
                s.activeCreatedWindow,
                s.activeSpaceId,
            ],
            (
                searchQuery: string,
                sourceProductFilter: string[],
                scoutFilter: string[],
                tagFilter: string[],
                priorityFilter: SignalReportPriority[],
                activeCreatedWindow: InboxCreatedWindow | null,
                activeSpaceId: SpaceId | null
            ): boolean =>
                appliedInboxSearch(searchQuery) !== undefined ||
                sourceProductFilter.length > 0 ||
                scoutFilter.length > 0 ||
                tagFilter.length > 0 ||
                priorityFilter.length > 0 ||
                activeCreatedWindow !== null ||
                activeSpaceId !== null,
        ],
        isScopedToMe: [
            (s) => [s.activeScope, s.user],
            (scope: InboxScope, user: UserType | null): boolean =>
                !!user?.uuid && (scope === INBOX_SCOPE_FOR_YOU || parseTeammateInboxScope(scope) === user.uuid),
        ],
        needsYouScopeAvailable: [
            (s) => [s.featureFlags],
            (featureFlags: FeatureFlagsSet): boolean => !!featureFlags[FEATURE_FLAGS.INBOX_NEEDS_YOU_SCOPE],
        ],
        // The scope the lists request and render with. A Needs you scope stored or shared while the flag
        // is off falls back to the default scope, so the list never applies a scope the picker cannot show.
        // The raw `scope` stays stored and in the URL.
        activeScope: [
            (s) => [s.scope, s.needsYouScopeAvailable],
            (scope: InboxScope, needsYouScopeAvailable: boolean): InboxScope =>
                scope === INBOX_SCOPE_NEEDS_YOU && !needsYouScopeAvailable ? INBOX_SCOPE_FOR_YOU : scope,
        ],
        // The flag is the rollout. The backend also lets every staff user sort by the model, but the menu stays
        // behind the flag so that staff on an instance with no scores do not get it.
        modelSortAvailable: [
            (s) => [s.featureFlags],
            (featureFlags: FeatureFlagsSet): boolean => !!featureFlags[FEATURE_FLAGS.INBOX_MODEL_SORT],
        ],
        // The sort the list requests and renders with. A persisted sort the menu no longer offers, or a
        // flagged sort persisted while it was available, falls back to the default.
        activeSortField: [
            (s) => [s.sortField, s.sortDirection, s.modelSortAvailable],
            (
                sortField: InboxSortField,
                sortDirection: InboxSortDirection,
                modelSortAvailable: boolean
            ): InboxSortField =>
                isOfferedSort(currentSortField(sortField), sortDirection, { modelSortAvailable })
                    ? currentSortField(sortField)
                    : DEFAULT_SORT_FIELD,
        ],
        activeSortDirection: [
            (s) => [s.sortField, s.sortDirection, s.modelSortAvailable],
            (
                sortField: InboxSortField,
                sortDirection: InboxSortDirection,
                modelSortAvailable: boolean
            ): InboxSortDirection =>
                isOfferedSort(currentSortField(sortField), sortDirection, { modelSortAvailable })
                    ? sortDirection
                    : DEFAULT_SORT_DIRECTION,
        ],
        allReportsByDefault: [
            (s) => [s.featureFlags],
            (featureFlags: FeatureFlagsSet): boolean => isSelfDrivingQuillUi(featureFlags),
        ],
        timeWindowAvailable: [
            (s) => [s.featureFlags],
            (featureFlags: FeatureFlagsSet): boolean => !!featureFlags[FEATURE_FLAGS.INBOX_TIME_WINDOW],
        ],
        // The window the list requests with. A stored window does nothing while its flag is off, so
        // a window persisted before the flag went off cannot narrow a list that has no control for it.
        activeCreatedWindow: [
            (s) => [s.createdWindow, s.timeWindowAvailable],
            (createdWindow: InboxCreatedWindow | null, timeWindowAvailable: boolean): InboxCreatedWindow | null =>
                timeWindowAvailable ? createdWindow : null,
        ],
        sourceFilterAvailable: [
            (s) => [s.featureFlags],
            (featureFlags: FeatureFlagsSet): boolean => !!featureFlags[FEATURE_FLAGS.INBOX_SOURCE_FILTER],
        ],
        // The source and scout selection the lists request with. Like the created window, a stored or
        // shared selection does nothing while its flag is off, so it cannot narrow a list that has no
        // control for it. The raw values stay stored and in the URL.
        activeSourceProductFilter: [
            (s) => [s.sourceProductFilter, s.sourceFilterAvailable],
            (sourceProductFilter: string[], sourceFilterAvailable: boolean): string[] =>
                sourceFilterAvailable ? sourceProductFilter : [],
        ],
        activeScoutFilter: [
            (s) => [s.scoutFilter, s.sourceFilterAvailable],
            (scoutFilter: string[], sourceFilterAvailable: boolean): string[] =>
                sourceFilterAvailable ? scoutFilter : [],
        ],
        tagFilterAvailable: [
            (s) => [s.featureFlags],
            (featureFlags: FeatureFlagsSet): boolean => !!featureFlags[FEATURE_FLAGS.INBOX_TAG_FILTER],
        ],
        // Like the source selection, a stored or shared tag selection does nothing while its flag is off.
        activeTagFilter: [
            (s) => [s.tagFilter, s.tagFilterAvailable],
            (tagFilter: string[], tagFilterAvailable: boolean): string[] => (tagFilterAvailable ? tagFilter : []),
        ],
        spaceFilterAvailable: [
            (s) => [s.featureFlags, s.receivedFeatureFlags, s.currentTeamId],
            (featureFlags: FeatureFlagsSet, receivedFeatureFlags: boolean, currentTeamId: number | null): boolean =>
                receivedFeatureFlags && isSelfDrivingSpacesEnabled(featureFlags) && currentTeamId !== null,
        ],
        activeSpaceId: [
            (s) => [s.spaceId, s.spaceFilterAvailable],
            (spaceId: SpaceId | null, spaceFilterAvailable: boolean): SpaceId | null =>
                spaceFilterAvailable && spaceId && isSpaceId(spaceId) ? spaceId : null,
        ],
        // The stored state filter can name states the current user cannot see: a staff-only state
        // from a shared link, or one persisted before staff access changed. The list and the filter
        // control read this narrowed view, so a hidden state can never strand the list on a
        // selection the control has no checkbox to clear. The raw `stateFilter` stays stored and in
        // the URL, so a staff user opening the same link still gets the full selection.
        visibleStateFilter: [
            (s) => [s.stateFilter, s.user],
            (stateFilter: InboxReportSectionKey[], user: UserType | null): InboxReportSectionKey[] =>
                stateFilter.filter((key) => user?.is_staff || !INBOX_STAFF_ONLY_REPORT_SECTION_KEYS.includes(key)),
        ],
        // The window a ranking sort applies on its own is that sort's default, so it does not count.
        nonDefaultReportFilterCount: [
            (s) => [
                s.visibleStateFilter,
                s.priorityFilter,
                s.activeCreatedWindow,
                s.activeSortField,
                s.activeSourceProductFilter,
                s.activeScoutFilter,
                s.activeTagFilter,
                s.activeSpaceId,
            ],
            (
                visibleStateFilter: InboxReportSectionKey[],
                priorityFilter: SignalReportPriority[],
                activeCreatedWindow: InboxCreatedWindow | null,
                activeSortField: InboxSortField,
                activeSourceProductFilter: string[],
                activeScoutFilter: string[],
                activeTagFilter: string[],
                activeSpaceId: SpaceId | null
            ): number => {
                const defaultCreatedWindow = isRankingSortField(activeSortField) ? MODEL_SORT_DEFAULT_WINDOW : null
                return [
                    !isDefaultStateFilter(visibleStateFilter),
                    priorityFilter.length > 0,
                    activeCreatedWindow !== null && activeCreatedWindow !== defaultCreatedWindow,
                    activeSourceProductFilter.length > 0 || activeScoutFilter.length > 0,
                    activeTagFilter.length > 0,
                    activeSpaceId !== null,
                ].filter(Boolean).length
            },
        ],
    }),

    subscriptions(({ actions, values }) => ({
        // Rows loaded with a model sort carry no merge key. Without a reload, the Recommended merge
        // would show them in an arbitrary order.
        modelSortAvailable: (available: boolean, wasAvailable: boolean | undefined) => {
            if (wasAvailable && !available && isRankingSortField(values.sortField)) {
                actions.resetUnavailableSort()
            }
        },
        sourceFilterAvailable: (available: boolean, wasAvailable: boolean | undefined) => {
            const hasSelection = values.sourceProductFilter.length > 0 || values.scoutFilter.length > 0
            if (wasAvailable !== undefined && available !== wasAvailable && hasSelection) {
                actions.sourceFilterAvailabilityChanged()
            }
        },
        tagFilterAvailable: (available: boolean, wasAvailable: boolean | undefined) => {
            if (wasAvailable !== undefined && available !== wasAvailable && values.tagFilter.length > 0) {
                actions.tagFilterAvailabilityChanged()
            }
        },
        needsYouScopeAvailable: (available: boolean, wasAvailable: boolean | undefined) => {
            if (wasAvailable !== undefined && available !== wasAvailable && values.scope === INBOX_SCOPE_NEEDS_YOU) {
                actions.needsYouScopeAvailabilityChanged()
            }
        },
        spaceFilterAvailable: (available: boolean, wasAvailable: boolean | undefined) => {
            if (available && wasAvailable === false) {
                const rawSpaceId = router.values.searchParams[SPACE_ID_URL_KEY]
                if (isSpaceId(rawSpaceId) && values.spaceId !== rawSpaceId) {
                    actions.setFilters({ ...values.filterState, spaceId: rawSpaceId })
                    return
                }
            }
            if (wasAvailable && !available && values.spaceId !== null) {
                actions.spaceFilterAvailabilityChanged()
            }
        },
    })),

    // Before `urlToAction`, so a shared link still wins over the migrated sort.
    afterMount(({ actions, values }) => {
        if (
            (values.sortField as string) === 'personal' ||
            (!values.hasUserChosenSort && isLegacyDefaultSort(values.sortField, values.sortDirection))
        ) {
            actions.migrateLegacyDefaultSort()
        }
    }),

    actionToUrl(({ values }) => {
        // Every filter mutation rewrites the current URL from the full (non-default) filter state.
        const toUrl = (): [string, Record<string, any>, any, { replace: boolean }] =>
            currentUrlWithFilters(values, { spaceFilterAvailable: values.spaceFilterAvailable })
        // `setFilters` is intentionally absent: it only fires while hydrating from the URL, which is
        // already the source of truth in that path, so re-deriving the URL from it would be redundant.
        return {
            setScope: toUrl,
            applyDefaultScope: toUrl,
            setSort: toUrl,
            resetUnavailableSort: toUrl,
            setCreatedWindow: toUrl,
            applyDefaultCreatedWindow: toUrl,
            toggleSourceProduct: toUrl,
            toggleScout: toUrl,
            clearScoutFilter: toUrl,
            setSourceFilter: toUrl,
            toggleTag: toUrl,
            setTagFilter: toUrl,
            setSpaceId: toUrl,
            togglePriority: toUrl,
            setPriorityFilter: toUrl,
            toggleState: toUrl,
            setSearchQuery: toUrl,
            clearFilters: toUrl,
        }
    }),

    urlToAction(({ actions, values }) => {
        const applyFromUrl = (_: unknown, searchParams: Record<string, any>): void => {
            if (!hasFilterUrlParams(searchParams, values.spaceFilterAvailable)) {
                // Bare inbox URL: keep the persisted state, but reflect any non-default filters back
                // into the URL so the current view is immediately shareable.
                const desired = filterSearchParams(values, { spaceFilterAvailable: values.spaceFilterAvailable })
                if (Object.keys(desired).length > 0) {
                    router.actions.replace(
                        router.values.location.pathname,
                        { ...router.values.searchParams, ...desired },
                        router.values.hashParams
                    )
                }
                return
            }

            // A shared link is authoritative: apply the params it carries and reset the rest to defaults.
            // Only dispatch when something actually changed — urlToAction also fires on plain navigation
            // (opening a report, switching tabs), and we don't want a redundant list refresh each time.
            const parsed = parseFilterSearchParams(searchParams, {
                modelSortAvailable: values.modelSortAvailable,
                spaceFilterAvailable: values.spaceFilterAvailable,
            })
            if (hasFilterStateChanged(values, parsed)) {
                actions.setFilters(parsed)
            }
        }

        const isSpacesRouteActive = (tab: string | undefined): boolean =>
            tab === 'spaces' && values.spaceFilterAvailable

        return {
            [urls.inbox()]: applyFromUrl,
            [urls.inbox(':tab')]: ({ tab }, searchParams) => {
                if (tab !== 'scout-trials' && !isSpacesRouteActive(tab)) {
                    applyFromUrl({ tab }, searchParams)
                }
            },
            [urls.inboxScratchpad()]: applyFromUrl,
            [urls.inboxFindings()]: applyFromUrl,
            [urls.inboxRuns()]: applyFromUrl,
            [urls.inboxTriage()]: applyFromUrl,
            [urls.inboxScout(':skillName')]: applyFromUrl,
            [urls.inboxScout(':skillName', ':findingId')]: applyFromUrl,
            [urls.inboxReport(':tab', ':reportId')]: ({ tab, reportId }, searchParams) => {
                if (!isSpacesRouteActive(tab)) {
                    applyFromUrl({ tab, reportId }, searchParams)
                }
            },
        }
    }),

    // After `urlToAction`, so a shared link hydrates first and counts as the person's chosen scope.
    subscriptions(({ actions, values }) => ({
        // The Quill list groups the reports for the person above the others, so it starts from the whole
        // project. A scope the person picked stays.
        allReportsByDefault: (byDefault: boolean) => {
            if (byDefault && values.scope === INBOX_SCOPE_FOR_YOU && !values.hasUserChosenScope) {
                actions.applyDefaultScope(INBOX_SCOPE_ENTIRE_PROJECT)
            }
        },
    })),

    afterMount(({ actions }) => {
        actions.loadAvailableReviewers()
    }),
])
