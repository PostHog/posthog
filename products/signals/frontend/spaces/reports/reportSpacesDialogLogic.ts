import { MakeLogicType, actions, connect, events, getContext, kea, listeners, path, reducers, selectors } from 'kea'

import { toast } from '@posthog/quill'

import { type FeatureFlagsSet, featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'

import {
    signalsReportsRetrieve,
    signalsSpacesReportsCreate,
    signalsSpacesReportsDestroy,
} from 'products/signals/frontend/generated/api'

import { inboxSceneLogic } from '../../inbox/inboxSceneLogic'
import { inboxReportDetailLogic } from '../../inbox/logics/inboxReportDetailLogic'
import { reportListLogic, sectionListLogicProps } from '../../inbox/logics/reportListLogic'
import { INBOX_REPORT_SECTION_KEYS, type SignalReport } from '../../inbox/types'
import { isSelfDrivingSpacesEnabled, isSpacesGateAndTeamActive } from '../selfDrivingSpaces'
import { parseSpaceApiError } from '../spaceErrors'
import { spacesListLogic } from '../spacesListLogic'
import { refreshSpaceSurfaces } from '../spaceSync'
import type { SpaceId } from '../spaceTypes'
import {
    applyReportSpaceChangeToIds,
    diffReportSpaces,
    reportSpaceIds,
    type ReportSpaceChange,
    spaceReportsListLogicProps,
} from './reportSpaceIds'
import {
    captureReportRemovedFromSpace,
    captureReportSpacesDialogOpened,
    captureReportSpacesUpdated,
    type ReportSpacesDialogSurface,
} from './spaceReportsAnalytics'

export const SPACE_MEMBERSHIP_PENDING_REASON = 'Updating spaces for this report…'

type KeaContext = ReturnType<typeof getContext>

const pendingWritesByContext = new WeakMap<KeaContext, Set<string>>()
const dialogTokenCounterByContext = new WeakMap<KeaContext, number>()

function pendingWritesForContext(context: KeaContext = getContext()): Set<string> {
    let pending = pendingWritesByContext.get(context)
    if (!pending) {
        pending = new Set<string>()
        pendingWritesByContext.set(context, pending)
    }
    return pending
}

function nextDialogTokenForContext(context: KeaContext = getContext()): number {
    const next = (dialogTokenCounterByContext.get(context) ?? 0) + 1
    dialogTokenCounterByContext.set(context, next)
    return next
}

function isTeamActive(requestContext: KeaContext, teamId: number): boolean {
    return getContext() === requestContext && teamLogic.findMounted()?.values.currentTeamId === teamId
}

function mountedDialogForContext(requestContext: KeaContext): ReturnType<typeof reportSpacesDialogLogic.findMounted> {
    return getContext() === requestContext ? reportSpacesDialogLogic.findMounted() : null
}

function createWriteReleaser(pendingWrites: Set<string>, requestContext: KeaContext, reportId: string): () => void {
    let released = false
    return (): void => {
        if (released) {
            return
        }
        released = true
        if (pendingWrites.delete(reportId)) {
            mountedDialogForContext(requestContext)?.actions.reportMembershipWriteFinished(reportId)
        }
    }
}

function targetSpaceIdsForSync(spaceIds: readonly SpaceId[]): Set<SpaceId> {
    const ids = new Set<SpaceId>(spaceIds)
    const spacesList = spacesListLogic.findMounted()?.values.spaces
    if (spacesList) {
        for (const space of spacesList) {
            ids.add(space.id)
        }
    }
    return ids
}

function applyReportSpaceChangeToMountedSurfaces(
    reportId: string,
    change: ReportSpaceChange,
    spaceIdsToNotify: readonly SpaceId[]
): void {
    for (const sectionKey of INBOX_REPORT_SECTION_KEYS) {
        reportListLogic.findMounted(sectionListLogicProps(sectionKey))?.actions.setReportSpaceIds(reportId, change)
    }
    for (const spaceId of targetSpaceIdsForSync(spaceIdsToNotify)) {
        reportListLogic.findMounted(spaceReportsListLogicProps(spaceId))?.actions.setReportSpaceIds(reportId, change)
    }
    const detailLogic = inboxReportDetailLogic.findMounted({ reportId })
    if (detailLogic?.values.report) {
        const nextSpaceIds = applyReportSpaceChangeToIds(reportSpaceIds(detailLogic.values.report), change)
        detailLogic.actions.setReport({
            ...detailLogic.values.report,
            space_ids: nextSpaceIds,
        } as SignalReport)
    }
    const sceneLogic = inboxSceneLogic.findMounted()
    if (sceneLogic?.values.selectedReport?.id === reportId) {
        const nextSpaceIds = applyReportSpaceChangeToIds(reportSpaceIds(sceneLogic.values.selectedReport), change)
        sceneLogic.actions.seedSelectedReport({
            ...sceneLogic.values.selectedReport,
            space_ids: nextSpaceIds,
        } as SignalReport)
    }
}

async function refreshReportAfterMissingMembership(
    projectId: string,
    reportId: string,
    removedSpaceIds: readonly SpaceId[],
    isStillActive: () => boolean
): Promise<SpaceId[] | null> {
    if (!isStillActive()) {
        return null
    }
    try {
        const freshReport = await signalsReportsRetrieve(projectId, reportId)
        if (!isStillActive()) {
            return null
        }
        const freshSpaceIds = reportSpaceIds(freshReport)
        const affectedSpaceIds = [...new Set([...removedSpaceIds, ...freshSpaceIds])]
        const change: ReportSpaceChange = {
            kind: 'snapshot',
            spaceIds: freshSpaceIds,
            affectedSpaceIds,
        }
        for (const sectionKey of INBOX_REPORT_SECTION_KEYS) {
            reportListLogic.findMounted(sectionListLogicProps(sectionKey))?.actions.setReportSpaceIds(reportId, change)
        }
        for (const spaceId of targetSpaceIdsForSync(affectedSpaceIds)) {
            reportListLogic
                .findMounted(spaceReportsListLogicProps(spaceId))
                ?.actions.setReportSpaceIds(reportId, change)
        }
        const detailLogic = inboxReportDetailLogic.findMounted({ reportId })
        if (detailLogic) {
            detailLogic.actions.setReport(freshReport as unknown as SignalReport)
        }
        const sceneLogic = inboxSceneLogic.findMounted()
        if (sceneLogic?.values.selectedReportId === reportId) {
            sceneLogic.actions.seedSelectedReport(freshReport as unknown as SignalReport)
        }
        return freshSpaceIds
    } catch {
        // Best effort: the missing membership has already been dropped locally and space counts are reloading.
        return null
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface reportSpacesDialogLogicValues {
    featureFlags: FeatureFlagsSet // featureFlagLogic
    receivedFeatureFlags: boolean // featureFlagLogic
    currentTeamId: number | null // teamLogic
    dialogGeneration: number
    hasChanges: boolean
    initialSpaceIds: SpaceId[]
    isOpen: boolean
    openSurface: ReportSpacesDialogSurface | null
    pendingReportIds: string[]
    report: SignalReport | null
    reportTitle: string
    saveError: string | null
    saving: boolean
    selectedSpaceIds: SpaceId[]
    spacesEnabled: boolean
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface reportSpacesDialogLogicActions {
    closeDialog: () => {
        value: true
    }
    dropSpaceFromDialog: (
        reportId: string,
        spaceId: SpaceId
    ) => {
        reportId: string
        spaceId: string
    }
    openDialog: (
        report: SignalReport,
        surface: ReportSpacesDialogSurface
    ) => {
        report: SignalReport
        surface: ReportSpacesDialogSurface
    }
    removeReportFromSpace: (
        spaceId: SpaceId,
        report: SignalReport
    ) => {
        report: SignalReport
        spaceId: string
    }
    reportMembershipWriteFinished: (reportId: string) => {
        reportId: string
    }
    reportMembershipWriteStarted: (reportId: string) => {
        reportId: string
    }
    saveReportSpaces: () => {
        value: true
    }
    saveReportSpacesFailed: (
        error: string,
        committedSpaceIds: SpaceId[],
        selectedSpaceIds: SpaceId[]
    ) => {
        committedSpaceIds: string[]
        error: string
        selectedSpaceIds: string[]
    }
    saveReportSpacesSucceeded: (committedSpaceIds: SpaceId[]) => {
        committedSpaceIds: string[]
    }
    syncPendingReportIds: (reportIds: string[]) => {
        reportIds: string[]
    }
    toggleSpace: (spaceId: SpaceId) => {
        spaceId: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface reportSpacesDialogLogicMeta {
    __keaTypeGenInternalSelectorTypes: {
        spacesEnabled: (featureFlags: FeatureFlagsSet, receivedFeatureFlags: boolean) => boolean
        hasChanges: (initialSpaceIds: string[], selectedSpaceIds: string[]) => boolean
        reportTitle: (report: SignalReport | null) => string
        saving: (report: SignalReport | null, pendingReportIds: string[]) => boolean
    }
}

export type reportSpacesDialogLogicType = MakeLogicType<
    reportSpacesDialogLogicValues,
    reportSpacesDialogLogicActions,
    Record<string, any>,
    reportSpacesDialogLogicMeta
>

export const reportSpacesDialogLogic = kea<reportSpacesDialogLogicType>([
    path(['products', 'signals', 'spaces', 'reports', 'reportSpacesDialogLogic']),

    connect(() => ({
        values: [teamLogic, ['currentTeamId'], featureFlagLogic, ['featureFlags', 'receivedFeatureFlags']],
    })),

    actions({
        openDialog: (report: SignalReport, surface: ReportSpacesDialogSurface) => ({ report, surface }),
        closeDialog: true,
        toggleSpace: (spaceId: SpaceId) => ({ spaceId }),
        saveReportSpaces: true,
        saveReportSpacesSucceeded: (committedSpaceIds: SpaceId[]) => ({ committedSpaceIds }),
        saveReportSpacesFailed: (error: string, committedSpaceIds: SpaceId[], selectedSpaceIds: SpaceId[]) => ({
            error,
            committedSpaceIds,
            selectedSpaceIds,
        }),
        dropSpaceFromDialog: (reportId: string, spaceId: SpaceId) => ({ reportId, spaceId }),
        removeReportFromSpace: (spaceId: SpaceId, report: SignalReport) => ({ spaceId, report }),
        reportMembershipWriteStarted: (reportId: string) => ({ reportId }),
        reportMembershipWriteFinished: (reportId: string) => ({ reportId }),
        syncPendingReportIds: (reportIds: string[]) => ({ reportIds }),
    }),

    reducers({
        dialogGeneration: [
            0,
            {
                openDialog: () => nextDialogTokenForContext(),
                closeDialog: () => nextDialogTokenForContext(),
            },
        ],
        isOpen: [
            false,
            {
                openDialog: () => true,
                closeDialog: () => false,
                saveReportSpacesSucceeded: () => false,
            },
        ],
        openSurface: [
            null as ReportSpacesDialogSurface | null,
            {
                openDialog: (_, { surface }) => surface,
                closeDialog: () => null,
                saveReportSpacesSucceeded: () => null,
            },
        ],
        report: [
            null as SignalReport | null,
            {
                openDialog: (_, { report }) => report,
                closeDialog: () => null,
                saveReportSpacesSucceeded: () => null,
            },
        ],
        initialSpaceIds: [
            [] as SpaceId[],
            {
                openDialog: (_, { report }) => reportSpaceIds(report),
                closeDialog: () => [],
                saveReportSpacesSucceeded: () => [],
                saveReportSpacesFailed: (_, { committedSpaceIds }) => committedSpaceIds,
                dropSpaceFromDialog: (state, { spaceId }) => state.filter((id) => id !== spaceId),
            },
        ],
        selectedSpaceIds: [
            [] as SpaceId[],
            {
                openDialog: (_, { report }) => reportSpaceIds(report),
                toggleSpace: (state, { spaceId }) =>
                    state.includes(spaceId) ? state.filter((id) => id !== spaceId) : [...state, spaceId],
                closeDialog: () => [],
                saveReportSpacesSucceeded: () => [],
                saveReportSpacesFailed: (_, { selectedSpaceIds }) => selectedSpaceIds,
                dropSpaceFromDialog: (state, { spaceId }) => state.filter((id) => id !== spaceId),
            },
        ],
        saveError: [
            null as string | null,
            {
                openDialog: () => null,
                toggleSpace: () => null,
                saveReportSpaces: () => null,
                saveReportSpacesSucceeded: () => null,
                saveReportSpacesFailed: (_, { error }) => error,
                closeDialog: () => null,
            },
        ],
        pendingReportIds: [
            [] as string[],
            {
                reportMembershipWriteStarted: (state, { reportId }) =>
                    state.includes(reportId) ? state : [...state, reportId],
                reportMembershipWriteFinished: (state, { reportId }) => state.filter((id) => id !== reportId),
                syncPendingReportIds: (_, { reportIds }) => reportIds,
            },
        ],
    }),

    selectors({
        spacesEnabled: [
            (s) => [s.featureFlags, s.receivedFeatureFlags],
            (featureFlags: FeatureFlagsSet, receivedFeatureFlags: boolean): boolean =>
                receivedFeatureFlags && isSelfDrivingSpacesEnabled(featureFlags),
        ],
        hasChanges: [
            (s) => [s.initialSpaceIds, s.selectedSpaceIds],
            (initialSpaceIds: SpaceId[], selectedSpaceIds: SpaceId[]): boolean => {
                const diff = diffReportSpaces(initialSpaceIds, selectedSpaceIds)
                return diff.toAdd.length > 0 || diff.toRemove.length > 0
            },
        ],
        reportTitle: [
            (s) => [s.report],
            (report: SignalReport | null): string => report?.title?.trim() || 'Untitled report',
        ],
        saving: [
            (s) => [s.report, s.pendingReportIds],
            (report: SignalReport | null, pendingReportIds: string[]): boolean =>
                Boolean(report && pendingReportIds.includes(report.id)),
        ],
    }),

    listeners(({ actions, values }) => ({
        openDialog: ({ report, surface }) => {
            if (!values.spacesEnabled || pendingWritesForContext().has(report.id)) {
                actions.closeDialog()
                return
            }
            if (values.currentTeamId !== null) {
                captureReportSpacesDialogOpened(report.id, surface, reportSpaceIds(report).length)
            }
            const listLogic = spacesListLogic.findMounted()
            if (listLogic && listLogic.values.spacesUnavailable && !listLogic.values.spacesResponseLoading) {
                listLogic.actions.loadSpaces()
            }
        },
        saveReportSpaces: async () => {
            const requestContext = getContext()
            const saveGeneration = values.dialogGeneration
            const report = values.report
            const teamId = values.currentTeamId
            if (!values.spacesEnabled || !teamId || !report) {
                actions.saveReportSpacesFailed(
                    'Could not update spaces for this report right now.',
                    values.initialSpaceIds,
                    values.selectedSpaceIds
                )
                return
            }

            const pendingWrites = pendingWritesForContext(requestContext)
            if (pendingWrites.has(report.id)) {
                return
            }

            const { toAdd, toRemove } = diffReportSpaces(values.initialSpaceIds, values.selectedSpaceIds)
            if (toAdd.length === 0 && toRemove.length === 0) {
                actions.closeDialog()
                return
            }

            pendingWrites.add(report.id)
            actions.reportMembershipWriteStarted(report.id)
            const releaseWrite = createWriteReleaser(pendingWrites, requestContext, report.id)

            await executeReportSpacesSave({
                requestContext,
                saveGeneration,
                teamId,
                reportId: report.id,
                surface: values.openSurface,
                initialBaseline: [...values.initialSpaceIds],
                toAdd,
                toRemove,
                releaseWrite,
            })
        },
        removeReportFromSpace: async ({ spaceId, report }) => {
            const requestContext = getContext()
            const pendingWrites = pendingWritesForContext(requestContext)
            const teamId = values.currentTeamId
            if (pendingWrites.has(report.id) || !values.spacesEnabled || !teamId) {
                return
            }
            pendingWrites.add(report.id)
            actions.reportMembershipWriteStarted(report.id)
            const releaseWrite = createWriteReleaser(pendingWrites, requestContext, report.id)
            const projectId = String(teamId)
            const isStillActive = (): boolean => isSpacesGateAndTeamActive(requestContext, teamId)
            const removalDelta: ReportSpaceChange = {
                kind: 'delta',
                addedSpaceIds: [],
                removedSpaceIds: [spaceId],
            }
            try {
                await signalsSpacesReportsDestroy(projectId, spaceId, report.id)
                reconcileRemovedReportSpace(requestContext, teamId, report.id, spaceId, removalDelta, isStillActive)
                if (isStillActive()) {
                    captureReportRemovedFromSpace(spaceId, report.id)
                    toast.success({ title: 'Removed report from space' })
                }
            } catch (error) {
                const parsed = parseSpaceApiError(error, "Couldn't remove this report from the space. Try again.")
                if (parsed.status === 404) {
                    reconcileRemovedReportSpace(requestContext, teamId, report.id, spaceId, removalDelta, isStillActive)
                    await refreshReportAfterMissingMembership(projectId, report.id, [spaceId], isStillActive)
                    if (isStillActive()) {
                        toast.info({ title: 'Report was already removed from this space' })
                    }
                } else if (isStillActive()) {
                    toast.error({ title: parsed.message })
                }
            } finally {
                releaseWrite()
            }
        },
    })),

    events(({ actions }) => ({
        afterMount: () => {
            const pending = [...pendingWritesForContext()]
            if (pending.length > 0) {
                actions.syncPendingReportIds(pending)
            }
        },
    })),
])

interface ReportSpaceOperation {
    kind: 'add' | 'remove'
    spaceId: SpaceId
    promise: Promise<unknown>
}

interface SettledReportSpaceWrites {
    succeededAdds: SpaceId[]
    succeededRemoves: SpaceId[]
    failedAdds: SpaceId[]
    failedRemoves: SpaceId[]
    hadNotFoundDelete: boolean
    firstError: unknown
}

function classifySettledReportSpaceWrites(
    operations: readonly ReportSpaceOperation[],
    settled: readonly PromiseSettledResult<unknown>[]
): SettledReportSpaceWrites {
    const succeededAdds: SpaceId[] = []
    const succeededRemoves: SpaceId[] = []
    const failedAdds: SpaceId[] = []
    const failedRemoves: SpaceId[] = []
    let hadNotFoundDelete = false
    let firstError: unknown = null

    settled.forEach((result, index) => {
        const operation = operations[index]
        if (result.status === 'fulfilled') {
            ;(operation.kind === 'add' ? succeededAdds : succeededRemoves).push(operation.spaceId)
            return
        }
        if (operation.kind === 'remove' && parseSpaceApiError(result.reason, '').status === 404) {
            // A 404 on DELETE means the membership is already absent on the server.
            hadNotFoundDelete = true
            succeededRemoves.push(operation.spaceId)
            return
        }
        ;(operation.kind === 'add' ? failedAdds : failedRemoves).push(operation.spaceId)
        if (firstError === null) {
            firstError = result.reason
        }
    })

    return { succeededAdds, succeededRemoves, failedAdds, failedRemoves, hadNotFoundDelete, firstError }
}

function computePostSaveReportSpacesState(params: {
    currentBaseline: readonly SpaceId[]
    freshSpaceIds: SpaceId[] | null
    succeededAdds: readonly SpaceId[]
    succeededRemoves: readonly SpaceId[]
    failedAdds: readonly SpaceId[]
    failedRemoves: readonly SpaceId[]
}): { nextBaseline: SpaceId[]; nextSelectedSpaceIds: SpaceId[]; reconciledAllEdits: boolean } {
    const nextBaseline =
        params.freshSpaceIds ??
        applyReportSpaceChangeToIds(params.currentBaseline, {
            kind: 'delta',
            addedSpaceIds: params.succeededAdds,
            removedSpaceIds: params.succeededRemoves,
        })
    const nextSelectedSet = new Set(nextBaseline)
    for (const spaceId of params.failedAdds) {
        nextSelectedSet.add(spaceId)
    }
    for (const spaceId of params.failedRemoves) {
        nextSelectedSet.delete(spaceId)
    }
    const nextSelectedSpaceIds = [...nextSelectedSet]
    const remainingDiff = diffReportSpaces(nextBaseline, nextSelectedSpaceIds)
    const reconciledAllEdits =
        params.freshSpaceIds !== null && remainingDiff.toAdd.length === 0 && remainingDiff.toRemove.length === 0
    return { nextBaseline, nextSelectedSpaceIds, reconciledAllEdits }
}

function reconcileRemovedReportSpace(
    requestContext: ReturnType<typeof getContext>,
    teamId: number,
    reportId: string,
    spaceId: SpaceId,
    removalDelta: ReportSpaceChange,
    isStillActive: () => boolean
): void {
    if (!isTeamActive(requestContext, teamId)) {
        return
    }
    applyReportSpaceChangeToMountedSurfaces(reportId, removalDelta, [spaceId])
    if (isStillActive()) {
        refreshSpaceSurfaces([spaceId], 'report_membership', {
            requestContext,
            expectedTeamId: teamId,
        })
    }
    const mounted = mountedDialogForContext(requestContext)
    if (mounted?.values.report?.id === reportId) {
        mounted.actions.dropSpaceFromDialog(reportId, spaceId)
    }
}

function syncCommittedReportSpaces(
    requestContext: ReturnType<typeof getContext>,
    teamId: number,
    reportId: string,
    succeededAdds: readonly SpaceId[],
    succeededRemoves: readonly SpaceId[],
    isStillActive: () => boolean
): void {
    const succeededSpaceIds = [...succeededAdds, ...succeededRemoves]
    if (succeededSpaceIds.length === 0 || !isTeamActive(requestContext, teamId)) {
        return
    }
    applyReportSpaceChangeToMountedSurfaces(
        reportId,
        {
            kind: 'delta',
            addedSpaceIds: succeededAdds,
            removedSpaceIds: succeededRemoves,
        },
        succeededSpaceIds
    )
    if (isStillActive()) {
        refreshSpaceSurfaces(succeededSpaceIds, 'report_membership', {
            requestContext,
            expectedTeamId: teamId,
        })
    }
}

function reportSaveSpacesFailure(params: {
    mounted: ReturnType<typeof reportSpacesDialogLogic.build> | null
    isSameDialog: boolean
    firstError: unknown
    nextBaseline: SpaceId[]
    nextSelectedSpaceIds: SpaceId[]
    succeededCount: number
    isStillActive: () => boolean
}): void {
    if (params.isSameDialog && params.mounted) {
        const parsed = parseSpaceApiError(params.firstError, "Couldn't update spaces for this report. Try again.")
        params.mounted.actions.saveReportSpacesFailed(parsed.message, params.nextBaseline, params.nextSelectedSpaceIds)
        return
    }
    if (params.isStillActive()) {
        const parsed = parseSpaceApiError(params.firstError, 'Open Add to space and try again.')
        toast.error({
            title:
                params.succeededCount > 0
                    ? "Couldn't update all spaces for this report"
                    : "Couldn't update spaces for this report",
            description: parsed.message,
        })
    }
}

function finalizeSaveReportSpacesSuccess(params: {
    mounted: ReturnType<typeof reportSpacesDialogLogic.build> | null
    isSameDialog: boolean
    reportId: string
    toAddCount: number
    toRemoveCount: number
    surface: ReportSpacesDialogSurface | null
    nextBaseline: SpaceId[]
    isStillActive: () => boolean
}): void {
    if (params.isStillActive()) {
        captureReportSpacesUpdated(params.reportId, params.toAddCount, params.toRemoveCount, params.surface)
        if (params.isSameDialog && params.mounted) {
            toast.success({ title: 'Updated spaces for this report' })
            params.mounted.actions.saveReportSpacesSucceeded(params.nextBaseline)
        }
    } else if (params.isSameDialog && params.mounted) {
        params.mounted.actions.closeDialog()
    }
}

function buildReportSpaceOperations(
    projectId: string,
    reportId: string,
    toAdd: readonly SpaceId[],
    toRemove: readonly SpaceId[]
): ReportSpaceOperation[] {
    return [
        ...toAdd.map((spaceId) => ({
            kind: 'add' as const,
            spaceId,
            promise: signalsSpacesReportsCreate(projectId, spaceId, { report_ids: [reportId] }),
        })),
        ...toRemove.map((spaceId) => ({
            kind: 'remove' as const,
            spaceId,
            promise: signalsSpacesReportsDestroy(projectId, spaceId, reportId),
        })),
    ]
}

async function executeReportSpacesSave(params: {
    requestContext: ReturnType<typeof getContext>
    saveGeneration: number
    teamId: number
    reportId: string
    surface: ReportSpacesDialogSurface | null
    initialBaseline: SpaceId[]
    toAdd: SpaceId[]
    toRemove: SpaceId[]
    releaseWrite: () => void
}): Promise<void> {
    const {
        requestContext,
        saveGeneration,
        teamId,
        reportId,
        surface,
        initialBaseline,
        toAdd,
        toRemove,
        releaseWrite,
    } = params
    const projectId = String(teamId)
    const isStillActive = (): boolean => isSpacesGateAndTeamActive(requestContext, teamId)

    try {
        const operations = buildReportSpaceOperations(projectId, reportId, toAdd, toRemove)
        const settled = await Promise.allSettled(operations.map((op) => op.promise))
        const outcome = classifySettledReportSpaceWrites(operations, settled)

        syncCommittedReportSpaces(
            requestContext,
            teamId,
            reportId,
            outcome.succeededAdds,
            outcome.succeededRemoves,
            isStillActive
        )

        const freshSpaceIds = outcome.hadNotFoundDelete
            ? await refreshReportAfterMissingMembership(projectId, reportId, outcome.succeededRemoves, isStillActive)
            : null

        const mounted = mountedDialogForContext(requestContext)
        const isSameDialog = Boolean(mounted && mounted.values.dialogGeneration === saveGeneration)
        const currentBaseline = isSameDialog && mounted ? mounted.values.initialSpaceIds : initialBaseline
        const { nextBaseline, nextSelectedSpaceIds, reconciledAllEdits } = computePostSaveReportSpacesState({
            currentBaseline,
            freshSpaceIds,
            succeededAdds: outcome.succeededAdds,
            succeededRemoves: outcome.succeededRemoves,
            failedAdds: outcome.failedAdds,
            failedRemoves: outcome.failedRemoves,
        })

        if (outcome.firstError !== null && !reconciledAllEdits) {
            releaseWrite()
            reportSaveSpacesFailure({
                mounted,
                isSameDialog,
                firstError: outcome.firstError,
                nextBaseline,
                nextSelectedSpaceIds,
                succeededCount: outcome.succeededAdds.length + outcome.succeededRemoves.length,
                isStillActive,
            })
            return
        }

        const reconciledSpaceIds = reconciledAllEdits ? [...outcome.failedAdds, ...outcome.failedRemoves] : []
        if (reconciledSpaceIds.length > 0 && isStillActive()) {
            refreshSpaceSurfaces(reconciledSpaceIds, 'report_membership', {
                requestContext,
                expectedTeamId: teamId,
            })
        }

        releaseWrite()
        finalizeSaveReportSpacesSuccess({
            mounted,
            isSameDialog,
            reportId,
            toAddCount: toAdd.length,
            toRemoveCount: toRemove.length,
            surface,
            nextBaseline,
            isStillActive,
        })
    } finally {
        releaseWrite()
    }
}

export function openReportSpacesDialog(report: SignalReport, surface: ReportSpacesDialogSurface): void {
    if (pendingWritesForContext().has(report.id)) {
        return
    }
    if (!reportSpacesDialogLogic.findMounted()) {
        reportSpacesDialogLogic.mount()
    }
    reportSpacesDialogLogic.actions.openDialog(report, surface)
}
