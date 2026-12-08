import { deepEqual as equal } from 'fast-equals'
import { useActions, useValues } from 'kea'
import { useState } from 'react'

import {
    Callout,
    CalloutContent,
    CalloutDescription,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Text,
} from '@posthog/quill'

import { QuillDateRangeButton } from 'lib/components/DateFilter/QuillDateRangeButton'
import { QuillTestAccountFilterSwitch } from 'lib/components/QuillTestAccountFilterSwitch'
import UniversalFilters from 'lib/components/UniversalFilters/UniversalFilters'
import { isUniversalGroupFilterLike } from 'lib/components/UniversalFilters/utils'
import { hasPageFilter } from 'scenes/session-recordings/utils'

import { uiCustomizationLogic } from '~/layout/uiCustomizationLogic'
import { FilterLogicalOperator, UniversalFiltersGroup } from '~/types'

import { stripSessionIds } from '../playlist/playlistUtils'
import { QuillSaveFiltersModal } from '../playlist/QuillSaveFiltersModal'
import { SavedFilterEditedBar } from '../playlist/SavedFilterEditedBar'
import {
    accountFilterTestAccountsStorage,
    defaultRecordingDurationFilter,
    withSessionReplayListPatch,
} from '../playlist/sessionRecordingsPlaylistLogic'
import { QuillDurationFilter } from './QuillDurationFilter'
import { QuillEventMatchScopeSelect } from './QuillEventMatchScopeSelect'
import { QuillProductAnalyticsOverLimitCallout } from './QuillProductAnalyticsOverLimitCallout'
import { deriveOperand } from './recordingsQueryConversions'
import {
    RecordingsUniversalFilterAddFilterPopover,
    RecordingsUniversalFilterGroup,
    ReplayUniversalFiltersEmbedProps,
    SessionIdsFilterChip,
} from './RecordingsUniversalFiltersEmbed'
import { sessionRecordingSavedFiltersLogic } from './sessionRecordingSavedFiltersLogic'
import { usePendingSavedFilterApplication } from './usePendingSavedFilterApplication'
import { useReplayTaxonomicGroupTypes } from './useReplayTaxonomicGroupTypes'

const DATE_OPTIONS = [
    { key: 'Last 24 hours', values: ['-24h'] },
    { key: 'Last 3 days', values: ['-3d'] },
    { key: 'Last 7 days', values: ['-7d'] },
    { key: 'Last 30 days', values: ['-30d'] },
    { key: 'All time', values: ['-5y'] },
]

const OPERAND_LABELS: Record<FilterLogicalOperator, string> = {
    [FilterLogicalOperator.And]: 'all',
    [FilterLogicalOperator.Or]: 'any',
}

export function QuillReplayFiltersTab({
    filters,
    setFilters,
    applySavedFilter,
    allowReplayHogQLFilters = false,
    pinnedFilters,
}: ReplayUniversalFiltersEmbedProps): JSX.Element {
    const [saveModalOpen, setSaveModalOpen] = useState(false)
    const taxonomicGroupTypes = useReplayTaxonomicGroupTypes(allowReplayHogQLFilters)

    const { appliedSavedFilter, appliedSavedFilterFilters } = useValues(sessionRecordingSavedFiltersLogic)
    const { uiConfiguration } = useValues(uiCustomizationLogic)
    const { updateUiConfiguration } = useActions(uiCustomizationLogic)
    usePendingSavedFilterApplication(applySavedFilter ?? setFilters)

    const operand = deriveOperand(filters.filter_group)
    const durationFilter = filters.duration?.[0] ?? defaultRecordingDurationFilter
    const savedFilterEdited = !!appliedSavedFilter && !equal(appliedSavedFilterFilters, stripSessionIds(filters))

    const setOperand = (type: FilterLogicalOperator): void => {
        // The displayed operand can come from a legacy inner group, so picking it again must not rewrite
        // the group or mark a saved filter as edited.
        if (type === operand) {
            return
        }
        let values = filters.filter_group.values
        if (values.length === 1) {
            values = [{ ...(values[0] as UniversalFiltersGroup), type }]
        }
        setFilters({ filter_group: { type, values } })
    }

    const firstGroup = filters.filter_group.values[0]

    return (
        <div className="flex flex-col gap-4">
            <QuillProductAnalyticsOverLimitCallout />
            {savedFilterEdited && (
                <SavedFilterEditedBar filters={filters} onSaveAsCopy={() => setSaveModalOpen(true)} />
            )}

            <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                    <Text size="sm" render={<span />}>
                        Match
                    </Text>
                    <Select value={operand} onValueChange={(value) => value && setOperand(value)}>
                        <SelectTrigger aria-label="Match all or any filters" data-attr="replay-filters-match">
                            <SelectValue>{(value: FilterLogicalOperator) => OPERAND_LABELS[value]}</SelectValue>
                        </SelectTrigger>
                        <SelectContent>
                            <SelectItem value={FilterLogicalOperator.And}>all</SelectItem>
                            <SelectItem value={FilterLogicalOperator.Or}>any</SelectItem>
                        </SelectContent>
                    </Select>
                    <Text size="sm" render={<span />}>
                        filters
                    </Text>
                    <QuillEventMatchScopeSelect filters={filters} setFilters={setFilters} />
                </div>
                <QuillTestAccountFilterSwitch
                    checked={!!filters.filter_test_accounts}
                    onChange={(checked) => {
                        setFilters({ filter_test_accounts: checked })
                        accountFilterTestAccountsStorage.set(checked)
                        updateUiConfiguration(
                            withSessionReplayListPatch(uiConfiguration, { filter_test_accounts: checked })
                        )
                    }}
                />
            </div>

            <UniversalFilters
                rootKey="session-recordings"
                group={filters.filter_group}
                taxonomicGroupTypes={taxonomicGroupTypes}
                onChange={(filterGroup) => setFilters({ filter_group: filterGroup })}
            >
                {/* The filter search scopes to the first nested group. It and the filter values stay on the
                    taxonomic filter, which is LemonUI, so they opt out of quill's token scope. */}
                {firstGroup && isUniversalGroupFilterLike(firstGroup) && (
                    <div data-not-quill className="min-w-0">
                        <UniversalFilters
                            rootKey="session-recordings.nested"
                            group={firstGroup}
                            taxonomicGroupTypes={taxonomicGroupTypes}
                            onChange={(nestedGroup) =>
                                setFilters({
                                    filter_group: {
                                        ...filters.filter_group,
                                        values: [nestedGroup, ...filters.filter_group.values.slice(1)],
                                    },
                                })
                            }
                        >
                            <RecordingsUniversalFilterAddFilterPopover taxonomicGroupTypes={taxonomicGroupTypes} />
                        </UniversalFilters>
                    </div>
                )}

                <div className="flex flex-wrap items-center gap-2">
                    <QuillDateRangeButton
                        dateRange={{ date_from: filters.date_from ?? '-3d', date_to: filters.date_to }}
                        onChange={({ date_from, date_to }) => setFilters({ date_from, date_to })}
                        dateOptions={DATE_OPTIONS}
                    />
                    <QuillDurationFilter
                        filter={durationFilter}
                        onChange={(duration) => setFilters({ duration: [duration] })}
                    />
                    <div data-not-quill className="contents">
                        <RecordingsUniversalFilterGroup pinnedFilters={pinnedFilters} />
                        {!!filters.session_ids?.length && (
                            <SessionIdsFilterChip sessionIds={filters.session_ids} setFilters={setFilters} />
                        )}
                    </div>
                </div>
            </UniversalFilters>

            {hasPageFilter(filters) && (
                <Callout tone="info">
                    <CalloutContent>
                        <CalloutDescription>
                            Filtering on a URL matches pageview events from anywhere in the session, including time the
                            recording doesn't cover. "Visited page" only matches URLs captured in the video.
                        </CalloutDescription>
                    </CalloutContent>
                </Callout>
            )}

            <QuillSaveFiltersModal isOpen={saveModalOpen} setIsOpen={setSaveModalOpen} filters={filters} />
        </div>
    )
}
