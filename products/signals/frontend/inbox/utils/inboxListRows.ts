import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { userLogic } from 'scenes/userLogic'

import { inboxBulkActionsLogic } from '../logics/inboxBulkActionsLogic'
import { inboxFiltersLogic } from '../logics/inboxFiltersLogic'
import type { InboxRankingSortField, InboxSortDirection, InboxSortField } from '../logics/inboxFiltersLogic'
import { reportListLogic, sectionListLogicProps } from '../logics/reportListLogic'
import { INBOX_REPORT_SECTION_KEYS, InboxReportSectionKey, InboxScope, SignalReport } from '../types'
import { MergedReportRow, mergeReportRows, selectedFlatListSections } from './flatReportList'
import { inboxListGroups } from './reportFacts'
import { rankingSortScore } from './reportOrdering'
import { isSelfDrivingQuillUi } from './selfDrivingQuillUi'

export interface InboxListOrder {
    selectedSections: InboxReportSectionKey[]
    sortField: InboxSortField
    sortDirection: InboxSortDirection
    collapsePlans: boolean
    selectedReportIds: readonly string[]
    quillUi: boolean
    scope: InboxScope
    hasActiveFilters: boolean
    currentUserUuid: string | null
}

export interface InboxListRows {
    forYou: MergedReportRow[]
    others: MergedReportRow[]
    /** Every row in the order the list shows them: the For you group first, when the list has one. */
    rows: MergedReportRow[]
}

/**
 * The Reports list's rows in the order it renders them. The list, report navigation, and the rank on
 * impressions and outcome events all read this, so a position means the same row everywhere.
 */
export function inboxListRows(
    reportsBySection: Record<InboxReportSectionKey, SignalReport[]>,
    { selectedSections, sortField, sortDirection, collapsePlans, selectedReportIds, ...grouping }: InboxListOrder
): InboxListRows {
    const merged = mergeReportRows(reportsBySection, selectedSections, sortField, sortDirection, {
        collapsePlans,
        selectedReportIds,
    })
    const { forYou, others } = inboxListGroups(merged, grouping)
    return { forYou, others, rows: [...forYou, ...others] }
}

/**
 * Under a model sort the unscored rows trail the scored ones, and a divider marks where they start. This is
 * that row, or null when the rows hold no scored row before it. A collapsed card reads the report whose place
 * it took.
 */
export function firstUnscoredRowId(
    rows: MergedReportRow[],
    rankingSortField: InboxRankingSortField | null
): string | null {
    if (!rankingSortField) {
        return null
    }
    const index = rows.findIndex(
        ({ report, slotReport }) => rankingSortScore(slotReport ?? report, rankingSortField) === null
    )
    return index > 0 ? rows[index].report.id : null
}

/** `inboxListRows` over the mounted inbox logics. Null when the inbox filters are not mounted. */
export function mountedInboxListRows(): (InboxListRows & { selectedSections: InboxReportSectionKey[] }) | null {
    const filterValues = inboxFiltersLogic.findMounted()?.values
    if (!filterValues) {
        return null
    }
    const user = userLogic.findMounted()?.values.user ?? null
    const featureFlags = featureFlagLogic.findMounted()?.values.featureFlags ?? {}
    const selectedSections = selectedFlatListSections(filterValues.visibleStateFilter, user?.is_staff ?? false)
    const reportsBySection = Object.fromEntries(
        INBOX_REPORT_SECTION_KEYS.map((sectionKey) => [
            sectionKey,
            reportListLogic.findMounted(sectionListLogicProps(sectionKey))?.values.reports ?? [],
        ])
    ) as Record<InboxReportSectionKey, SignalReport[]>
    const listRows = inboxListRows(reportsBySection, {
        selectedSections,
        sortField: filterValues.activeSortField,
        sortDirection: filterValues.activeSortDirection,
        collapsePlans: !!featureFlags[FEATURE_FLAGS.INBOX_CARDS_LINK_RELATED_REPORTS],
        selectedReportIds: inboxBulkActionsLogic.findMounted()?.values.selectedReportIds ?? [],
        quillUi: isSelfDrivingQuillUi(featureFlags),
        scope: filterValues.activeScope,
        hasActiveFilters: filterValues.hasActiveFilters,
        currentUserUuid: user?.uuid ?? null,
    })
    return { ...listRows, selectedSections }
}
