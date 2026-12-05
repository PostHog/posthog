import { useActions, useValues } from 'kea'
import { useState } from 'react'

import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuEmpty,
    DropdownMenuFilterProvider,
    DropdownMenuInput,
    DropdownMenuList,
    DropdownMenuRadioGroup,
    DropdownMenuRadioItem,
    DropdownMenuSeparator,
    FilterCheckboxSubMenu,
    FilterClearItem,
    FilterMenuTrigger,
    FilterOption,
    FilterRadioSubMenu,
    FilterSearchSubMenu,
    FilterSubMenu,
} from '@posthog/quill'

import { teamLogic } from 'scenes/teamLogic'
import { userLogic } from 'scenes/userLogic'

import { signalsReportsTagOptionsRetrieve } from '../../../generated/api'
import { SpaceFilterSubMenu } from '../../../spaces/reports/SpaceFilterSubMenu'
import { useSelfDrivingSpacesEnabled } from '../../../spaces/selfDrivingSpaces'
import {
    INBOX_CREATED_WINDOW_OPTIONS,
    INBOX_MODEL_SORT_OPTIONS,
    INBOX_PRIORITY_OPTIONS,
    INBOX_SORT_OPTIONS,
    inboxSortOptionKey,
    inboxSourceFilterLabel,
} from '../../filterOptions'
import { parseTeammateInboxScope, teammateInboxScope } from '../../inboxMembership'
import { inboxSceneLogic } from '../../inboxSceneLogic'
import {
    InboxCreatedWindow,
    InboxSourceSelection,
    inboxFiltersLogic,
    isDefaultStateFilter,
} from '../../logics/inboxFiltersLogic'
import { scoutFleetLogic } from '../../logics/scoutFleetLogic'
import { signalSourcesLogic } from '../../signalSourcesLogic'
import {
    INBOX_REPORT_SECTION_LABEL,
    INBOX_SCOPE_CLAIMED_BY_YOU,
    INBOX_SCOPE_ENTIRE_PROJECT,
    INBOX_SCOPE_FOR_YOU,
    INBOX_SCOPE_NEEDS_YOU,
    InboxReportSectionKey,
    InboxScope,
    SignalReportPriority,
} from '../../types'
import { selectedFlatListSections } from '../../utils/flatReportList'
import { buildInboxSourceChoices, singleInboxSourceSelection } from '../../utils/inboxSourceFilter'

const ANY_TIME = 'any'

interface ScopeOption {
    value: InboxScope
    label: string
    /** What the search box matches, when it is more than the label. */
    searchText?: string
}

function scopeOptionsFor(needsYouScopeAvailable: boolean): ScopeOption[] {
    return [
        { value: INBOX_SCOPE_ENTIRE_PROJECT, label: 'All reports' },
        { value: INBOX_SCOPE_FOR_YOU, label: 'For you' },
        ...(needsYouScopeAvailable ? [{ value: INBOX_SCOPE_NEEDS_YOU, label: 'Needs you' }] : []),
        { value: INBOX_SCOPE_CLAIMED_BY_YOU, label: 'Assigned to you' },
    ]
}

const TIME_OPTIONS: FilterOption<InboxCreatedWindow | typeof ANY_TIME>[] = [
    { value: ANY_TIME, label: 'Any time' },
    ...INBOX_CREATED_WINDOW_OPTIONS.map(({ value, label }) => ({ value, label })),
]

const PRIORITY_OPTIONS: FilterOption<SignalReportPriority>[] = INBOX_PRIORITY_OPTIONS.map((priority) => ({
    value: priority,
    label: priority,
}))

const ALL_SOURCES = 'all'

function sourceValue(selection: InboxSourceSelection): string {
    return `${selection.kind}:${selection.value}`
}

function sourceSelection(value: string): InboxSourceSelection | null {
    if (value === ALL_SOURCES) {
        return null
    }
    const [kind, ...rest] = value.split(':')
    return { kind: kind as InboxSourceSelection['kind'], value: rest.join(':') }
}

function SourceChoicesStatus(): JSX.Element | null {
    const { sourceConfigs, sourceConfigsLoading } = useValues(signalSourcesLogic)
    const { loadSourceConfigs } = useActions(signalSourcesLogic)
    const { scoutConfigs, scoutConfigsLoading } = useValues(scoutFleetLogic)
    const { loadScoutConfigs } = useActions(scoutFleetLogic)

    const sourcesFailed = sourceConfigs === null && !sourceConfigsLoading
    const scoutsFailed = scoutConfigs === null && !scoutConfigsLoading
    if ((sourceConfigs === null && sourceConfigsLoading) || (scoutConfigs === null && scoutConfigsLoading)) {
        return (
            <div role="status" className="px-2 py-1.5 text-xs text-muted-foreground">
                Loading sources and scouts…
            </div>
        )
    }
    if (!sourcesFailed && !scoutsFailed) {
        return null
    }
    const failedLists = sourcesFailed && scoutsFailed ? 'sources and scouts' : sourcesFailed ? 'sources' : 'scouts'
    return (
        <div className="flex items-center justify-between gap-2 p-2 text-xs text-muted-foreground">
            {`Couldn't load the ${failedLists}.`}
            <Button
                size="sm"
                variant="outline"
                onClick={() => {
                    if (sourcesFailed) {
                        loadSourceConfigs()
                    }
                    if (scoutsFailed) {
                        loadScoutConfigs()
                    }
                }}
                data-attr="inbox-source-filter-retry"
            >
                Try again
            </Button>
        </div>
    )
}

function changed<Value>(before: readonly Value[], after: readonly Value[]): Value[] {
    return [...before.filter((value) => !after.includes(value)), ...after.filter((value) => !before.includes(value))]
}

/** The team's most-used report tags, the same options the control list's Tags filter offers. Loaded on first open. */
function useTagOptions(): { tags: string[] | null; loading: boolean; failed: boolean; load: () => void } {
    const { currentTeamId } = useValues(teamLogic)
    const [tags, setTags] = useState<string[] | null>(null)
    const [loading, setLoading] = useState(false)
    const [failed, setFailed] = useState(false)
    const load = (): void => {
        if (tags !== null || loading) {
            return
        }
        setLoading(true)
        setFailed(false)
        signalsReportsTagOptionsRetrieve(String(currentTeamId))
            .then((response) => setTags(response.tags))
            .catch(() => setFailed(true))
            .finally(() => setLoading(false))
    }
    return { tags, loading, failed, load }
}

/** Every control that shapes the report list, in one menu: sort and scope, then the filters, then Clear filters. */
export function QuillInboxFilterMenu(): JSX.Element {
    const {
        activeScope,
        needsYouScopeAvailable,
        activeSortField,
        activeSortDirection,
        modelSortAvailable,
        visibleStateFilter,
        priorityFilter,
        sourceProductFilter,
        scoutFilter,
        tagFilter,
        tagFilterAvailable,
        availableReviewers,
        knownTeammate,
        activeCreatedWindow,
        timeWindowAvailable,
        sourceFilterAvailable,
        hasActiveFilters,
    } = useValues(inboxFiltersLogic)
    const {
        setScope,
        setSort,
        toggleState,
        setPriorityFilter,
        setSourceFilter,
        setTagFilter,
        setCreatedWindow,
        clearFilters,
        setKnownTeammate,
        searchAvailableReviewers,
    } = useActions(inboxFiltersLogic)
    const { user } = useValues(userLogic)
    const { sourceConfigs, sourceConfigsLoading } = useValues(signalSourcesLogic)
    const { loadSourceConfigs } = useActions(signalSourcesLogic)
    const { scoutConfigs, scoutConfigsLoading, scoutNamesBySkill } = useValues(scoutFleetLogic)
    const { loadScoutConfigs } = useActions(scoutFleetLogic)
    const { isStaff } = useValues(inboxSceneLogic)
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    const tagOptions = useTagOptions()

    const sortOptions = [...INBOX_SORT_OPTIONS, ...(modelSortAvailable ? INBOX_MODEL_SORT_OPTIONS : [])]
    const stateOptions: FilterOption<InboxReportSectionKey>[] = selectedFlatListSections([], isStaff).map((key) => ({
        value: key,
        label: INBOX_REPORT_SECTION_LABEL[key],
    }))
    const teammateOptions: ScopeOption[] = availableReviewers
        .filter((reviewer) => reviewer.user_uuid !== user?.uuid)
        .map((reviewer) => ({
            value: teammateInboxScope(reviewer.user_uuid),
            label: reviewer.name || reviewer.email,
            searchText: [reviewer.name, reviewer.email].filter(Boolean).join(' '),
        }))
    // The loaded teammates are one page of search results. The scoped teammate keeps a row while a search
    // leaves them out, so the scope still shows as chosen.
    const scopedTeammate = parseTeammateInboxScope(activeScope)
    const scopeOptions: ScopeOption[] = [
        ...scopeOptionsFor(needsYouScopeAvailable),
        ...(scopedTeammate && !teammateOptions.some((option) => option.value === activeScope)
            ? [
                  {
                      value: activeScope,
                      label: knownTeammate?.uuid === scopedTeammate ? knownTeammate.label : 'A teammate',
                  },
              ]
            : []),
        ...teammateOptions,
    ]
    const pickScope = (next: InboxScope): void => {
        const teammate = teammateOptions.find((option) => option.value === next)
        const uuid = parseTeammateInboxScope(next)
        if (teammate && uuid) {
            setKnownTeammate(uuid, teammate.label)
        }
        setScope(next)
        searchAvailableReviewers('')
    }

    const choices = buildInboxSourceChoices({ sourceConfigs, scoutConfigs, sourceProductFilter, scoutFilter })
    const sourceOptions: FilterOption[] = [
        { value: ALL_SOURCES, label: 'All sources' },
        ...choices.sources.map((choice) => ({ value: sourceValue(choice), label: choice.label })),
        ...choices.scouts.map((choice) => ({ value: sourceValue(choice), label: `Scout · ${choice.label}` })),
    ]
    const hasSourceSelection = sourceProductFilter.length > 0 || scoutFilter.length > 0
    const selection = singleInboxSourceSelection(sourceProductFilter, scoutFilter)
    // Several sources from a shared link have no single row to check, so no row is checked and the label names them.
    const selectedSource = selection ? sourceValue(selection) : hasSourceSelection ? '' : ALL_SOURCES
    const sourceLabel =
        sourceOptions.find((option) => option.value === selectedSource)?.label ??
        inboxSourceFilterLabel(sourceProductFilter, scoutFilter, scoutNamesBySkill)
    // Unlike `hasActiveFilters`, the menu counts a status selection: it hides reports as much as a filter does.
    const filtersOn = hasActiveFilters || !isDefaultStateFilter(visibleStateFilter)

    return (
        <DropdownMenu
            onOpenChange={(open: boolean) => {
                // The Source rows come from the configured sources and scouts, which this page may not hold yet.
                if (open && sourceConfigs === null && !sourceConfigsLoading) {
                    loadSourceConfigs()
                }
                if (open && scoutConfigs === null && !scoutConfigsLoading) {
                    loadScoutConfigs()
                }
            }}
        >
            <FilterMenuTrigger active={filtersOn} dataAttr="inbox-filter-menu" />
            <DropdownMenuContent align="end" className="min-w-64">
                <FilterRadioSubMenu
                    label="Sort"
                    options={sortOptions.map((option) => ({
                        value: inboxSortOptionKey(option.field, option.direction),
                        label: option.label,
                    }))}
                    value={inboxSortOptionKey(activeSortField, activeSortDirection)}
                    onChange={(key) => {
                        const option = sortOptions.find((o) => inboxSortOptionKey(o.field, o.direction) === key)
                        if (option) {
                            setSort(option.field, option.direction)
                        }
                    }}
                    dataAttr="inbox-sort"
                />
                <DropdownMenuFilterProvider autoHighlight onValueChange={searchAvailableReviewers}>
                    <FilterSubMenu
                        label="Scope"
                        value={scopeOptions.find((option) => option.value === activeScope)?.label ?? ''}
                        dataAttr="inbox-scope"
                    >
                        <DropdownMenuInput autoFocus placeholder="Search teammates" aria-label="Search teammates" />
                        <DropdownMenuEmpty>No teammate matches</DropdownMenuEmpty>
                        <DropdownMenuList className="max-h-80 overflow-y-auto">
                            <DropdownMenuRadioGroup
                                value={activeScope}
                                onValueChange={(next) => pickScope(next as InboxScope)}
                            >
                                {scopeOptions.map((option) => (
                                    <DropdownMenuRadioItem
                                        key={option.value}
                                        value={option.value}
                                        label={option.searchText ?? option.label}
                                    >
                                        {option.label}
                                    </DropdownMenuRadioItem>
                                ))}
                            </DropdownMenuRadioGroup>
                        </DropdownMenuList>
                    </FilterSubMenu>
                </DropdownMenuFilterProvider>
                <DropdownMenuSeparator />
                <FilterCheckboxSubMenu
                    label="Status"
                    allLabel="All statuses"
                    pluralNoun="statuses"
                    options={stateOptions}
                    selected={visibleStateFilter}
                    onChange={(next) => changed(visibleStateFilter, next).forEach((state) => toggleState(state))}
                    dataAttr="inbox-state-filter"
                />
                <FilterCheckboxSubMenu
                    label="Priority"
                    allLabel="All priorities"
                    pluralNoun="priorities"
                    options={PRIORITY_OPTIONS}
                    selected={priorityFilter}
                    onChange={setPriorityFilter}
                    dataAttr="inbox-priority-filter"
                    optionDataAttr="inbox-priority-filter-option"
                />
                {timeWindowAvailable && (
                    <FilterRadioSubMenu
                        label="Time"
                        options={TIME_OPTIONS}
                        value={activeCreatedWindow ?? ANY_TIME}
                        defaultValue={ANY_TIME}
                        onChange={(value) => setCreatedWindow(value === ANY_TIME ? null : value)}
                        dataAttr="inbox-created-filter"
                    />
                )}
                {sourceFilterAvailable && (
                    <FilterSubMenu
                        label="Source"
                        value={sourceLabel}
                        active={hasSourceSelection}
                        dataAttr="inbox-source-filter"
                    >
                        <DropdownMenuRadioGroup
                            value={selectedSource}
                            onValueChange={(value) => setSourceFilter(sourceSelection(value as string))}
                        >
                            {sourceOptions.map((option) => (
                                <DropdownMenuRadioItem key={option.value} value={option.value}>
                                    {option.label}
                                </DropdownMenuRadioItem>
                            ))}
                        </DropdownMenuRadioGroup>
                        <SourceChoicesStatus />
                    </FilterSubMenu>
                )}
                {tagFilterAvailable && (
                    <FilterSearchSubMenu
                        label="Tags"
                        allLabel="Any tag"
                        pluralNoun="tags"
                        options={(tagOptions.tags ?? []).map((tag) => ({ value: tag, label: tag }))}
                        selected={tagFilter}
                        onChange={setTagFilter}
                        loading={tagOptions.loading}
                        error={tagOptions.failed ? "Couldn't load the tags." : undefined}
                        onRetry={tagOptions.load}
                        onOpen={tagOptions.load}
                        searchPlaceholder="Search tags"
                        emptyText="No tag matches"
                        dataAttr="inbox-filter-tags"
                    />
                )}
                {spacesEnabled && <SpaceFilterSubMenu />}
                <FilterClearItem active={filtersOn} onClear={() => clearFilters()} dataAttr="inbox-filter-clear" />
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
