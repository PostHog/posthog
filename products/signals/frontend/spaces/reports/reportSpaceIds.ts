import type { SignalReportApi, SignalReportListApi } from 'products/signals/frontend/generated/api.schemas'

import type { ReportListLogicProps, ReportListSectionKey } from '../../inbox/logics/reportListLogic'
import type { SignalReport } from '../../inbox/types'
import { isSpaceId, type SpaceId } from '../spaceTypes'

export type ReportWithOptionalSpaceIds = SignalReport | SignalReportApi | SignalReportListApi

export function reportSpaceIds(report: ReportWithOptionalSpaceIds | null | undefined): SpaceId[] {
    if (!report) {
        return []
    }
    const raw = (report as Partial<Pick<SignalReportApi, 'space_ids'>>).space_ids
    if (!Array.isArray(raw)) {
        return []
    }
    return [...new Set(raw.filter((id): id is SpaceId => isSpaceId(id)))]
}

export interface ReportSpacesDiff {
    toAdd: SpaceId[]
    toRemove: SpaceId[]
}

export function diffReportSpaces(
    initialSpaceIds: readonly SpaceId[],
    selectedSpaceIds: readonly SpaceId[]
): ReportSpacesDiff {
    const initialSet = new Set(initialSpaceIds)
    const selectedSet = new Set(selectedSpaceIds)
    return {
        toAdd: [...selectedSet].filter((spaceId) => !initialSet.has(spaceId)),
        toRemove: [...initialSet].filter((spaceId) => !selectedSet.has(spaceId)),
    }
}

export function spaceReportSectionKey(spaceId: SpaceId): ReportListSectionKey {
    return `space:${spaceId}`
}

export function spaceReportsListLogicProps(spaceId: SpaceId): ReportListLogicProps {
    return {
        sectionKey: spaceReportSectionKey(spaceId),
        listParams: { space_id: spaceId },
        ignoreInboxFilters: true,
    }
}

export type ReportSpaceChange =
    | { kind: 'delta'; addedSpaceIds: readonly SpaceId[]; removedSpaceIds: readonly SpaceId[] }
    | { kind: 'snapshot'; spaceIds: readonly SpaceId[]; affectedSpaceIds: readonly SpaceId[] }

export function applyReportSpaceChangeToIds(current: readonly SpaceId[], change: ReportSpaceChange): SpaceId[] {
    if (change.kind === 'snapshot') {
        return [...new Set(change.spaceIds)]
    }
    const next = new Set(current)
    for (const id of change.addedSpaceIds) {
        next.add(id)
    }
    for (const id of change.removedSpaceIds) {
        next.delete(id)
    }
    return [...next]
}

export function reportSpaceChangeInvolvesSpace(change: ReportSpaceChange, spaceId: SpaceId): boolean {
    if (change.kind === 'delta') {
        return change.addedSpaceIds.includes(spaceId) || change.removedSpaceIds.includes(spaceId)
    }
    return change.affectedSpaceIds.includes(spaceId) || change.spaceIds.includes(spaceId)
}
