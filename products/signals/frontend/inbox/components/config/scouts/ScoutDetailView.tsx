import { useActions, useValues } from 'kea'
import { Suspense, useEffect, useRef } from 'react'

import { IconArrowLeft } from '@posthog/icons'
import { LemonButton, LemonSkeleton, LemonTabs } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { useAttachedContext } from 'products/posthog_ai/frontend/api/logics'

import { captureScoutAction, captureScoutDetailViewed } from '../../../inboxAnalytics'
import { inboxSceneLogic, ScoutDetailTab } from '../../../inboxSceneLogic'
import { scoutAiContextItems } from '../../../logics/scoutAiLogic'
import { scoutDetailLogic } from '../../../logics/scoutDetailLogic'
import { scoutFleetLogic } from '../../../logics/scoutFleetLogic'
import { scoutNotesLogic } from '../../../logics/scoutNotesLogic'
import { entriesForSkill, scratchpadLogic } from '../../../logics/scratchpadLogic'
import { scoutDisplayName } from '../../../utils/scoutRunsWindow'
import { QuillScoutDetailSummary } from './QuillScoutDetailSummary'
import { ScoutAskAiComposer } from './ScoutAskAiComposer'
import { ScoutAttentionBanner, ScoutDetailHeader } from './ScoutDetailHeader'
import { ScoutDialogs } from './ScoutDialogs'
import { ScoutEmissionCard } from './ScoutEmissionCard'
import { ScoutLearnedPanel } from './ScoutLearnedPanel'
import { ScoutLoadOlderButton } from './ScoutLoadOlderButton'
import { ScoutNotesPanel } from './ScoutNotesPanel'
import { ScoutReportCard } from './ScoutReportCard'
import { ScoutRunFilterPills, ScoutRunHistorySection } from './ScoutRunHistorySection'
import { ScoutTrials } from './trials/ScoutTrials'

// The reader brings the skill logics and renderers with it, so it loads only when someone opens the tab.
const ScoutInstructionsPanel = lazyWithRetry(() =>
    import('./instructions/ScoutInstructionsPanel').then((module) => ({ default: module.ScoutInstructionsPanel }))
)

/**
 * One scout's page, at `/inbox/scouts/:skillName`. The header says whether the scout is worth
 * keeping on; tabs below it hold what it produced (Reports, Runs, Signals) and what it carries
 * (Instructions, Told, Learned). Configuration lives behind the header's settings modal — this page is for
 * reading the scout, not adjusting it.
 *
 * Tabs rather than stacked sections because the sections restated each other's numbers and an
 * uncapped report list pushed the run history — the reason most people open the page — off the
 * first screen.
 */
export function ScoutDetailView({ skillName }: { skillName: string }): JSX.Element {
    const { scoutConfigs, scoutConfigsLoading, rollups } = useValues(scoutFleetLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const { startRunsPolling, stopRunsPolling, loadScoutConfigs } = useActions(scoutFleetLogic)
    const { scoutEntries } = useValues(scratchpadLogic)
    const { loadScoutEntries } = useActions(scratchpadLogic)
    const { toldCount } = useValues(scoutNotesLogic({ skillName }))
    const { touchedReportCount, emissionRows, historyRuns, scoutHasSignals, olderHistoryMayExist } = useValues(
        scoutDetailLogic({ skillName })
    )
    const { scoutDetailTab, isStaff } = useValues(inboxSceneLogic)
    const { currentTeamId } = useValues(teamLogic)
    const { setScoutDetailTab } = useActions(inboxSceneLogic)

    // Deep-linking straight to a scout (or a narrow viewport where the roster isn't mounted)
    // means nobody else is polling the runs window, so the header + rollup would read empty
    // defaults. Drive the same start/stop lifecycle the roster uses.
    useEffect(() => {
        startRunsPolling()
        return () => stopRunsPolling()
    }, [startRunsPolling, stopRunsPolling])

    useEffect(() => {
        loadScoutEntries(skillName)
    }, [skillName, loadScoutEntries])

    const config = scoutConfigs?.find((c) => c.skill_name === skillName) ?? null
    const rollup = rollups.get(skillName)
    const learnedCount = entriesForSkill(scoutEntries, skillName)?.length ?? 0
    const canAccessTrials = isStaff && currentTeamId === 2
    // Reports always leads, because what a scout filed is what the page is for. A scout whose recent
    // runs filed nothing may still have older reports, so the tab never depends on the window.
    const tab = (scoutDetailTab === 'trials' && !canAccessTrials ? null : scoutDetailTab) ?? 'reports'
    const scoutName = config ? scoutDisplayName(config) : null

    // Registered by the page as well as the AI panel, so the scout is already attached when the
    // panel composer mounts and sends the question at once. Any PostHog AI chat opened here gets it.
    useAttachedContext(config && scoutName ? scoutAiContextItems({ scoutId: config.id, skillName, scoutName }) : null)

    // Once per scout opened, as soon as its config resolves — the run rollup fills in a beat later
    // off the polled window, so the counts are whatever had loaded by then.
    const detailViewedForRef = useRef<string | null>(null)
    useEffect(() => {
        if (!config || detailViewedForRef.current === skillName) {
            return
        }
        detailViewedForRef.current = skillName
        captureScoutDetailViewed({
            skillName,
            scoutOrigin: config.scout_origin,
            enabled: config.enabled,
            emit: config.emit,
            runIntervalMinutes: config.run_interval_minutes,
            runCount: rollup?.runCount ?? 0,
            failedRunCount: rollup?.failedCount ?? 0,
            emittedSignalCount: rollup?.emittedCount ?? 0,
        })
    }, [skillName, config, rollup])

    // The page opens a pane with no click, so counting switch_detail_tab alone would miss the pane
    // most readers land on. Same property key as the switch, so one breakdown covers both ways of
    // arriving at a pane.
    const openTabCapturedForRef = useRef<string | null>(null)
    useEffect(() => {
        if (!config || openTabCapturedForRef.current === skillName) {
            return
        }
        openTabCapturedForRef.current = skillName
        captureScoutAction({
            actionType: 'open_detail_tab',
            surface: 'scout_detail',
            skillName,
            extra: { filter: tab },
        })
    }, [skillName, config, tab])

    if (scoutConfigs === null) {
        // Configs unresolved — never an empty fleet, which is `[]`. While the fetch is in flight
        // (the fleet logic starts it on mount, so a fresh deep link is loading from its first
        // render), hold a skeleton so "Scout not found" can't flash before we have the fleet to
        // look in. Once it has failed, say so and offer a retry. The back link stays either way.
        return (
            <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-auto px-4 py-3">
                <div className="flex">
                    <BackToScouts />
                </div>
                {scoutConfigsLoading ? (
                    <>
                        <LemonSkeleton className="h-24 w-full rounded" />
                        <LemonSkeleton className="h-40 w-full rounded" />
                    </>
                ) : (
                    <div className="flex items-center gap-3 rounded border border-danger bg-danger-highlight px-4 py-3.5">
                        <span className="flex-1 text-xs text-danger">
                            Couldn't load this scout. The scout API may be unavailable or this project may not be
                            enrolled yet.
                        </span>
                        <LemonButton type="secondary" size="small" status="danger" onClick={() => loadScoutConfigs()}>
                            Retry
                        </LemonButton>
                    </div>
                )}
            </div>
        )
    }

    if (config === null) {
        return (
            <div className="flex min-h-0 flex-1 flex-col overflow-auto px-4 py-3">
                <div className="flex">
                    <BackToScouts />
                </div>
                <div className="flex flex-1 items-center justify-center text-sm text-tertiary">Scout not found.</div>
            </div>
        )
    }

    const signalCount = emissionRows.length
    const windowEmittedCount = rollup?.emittedCount ?? 0
    const countLabel = (count: number, mayContinue: boolean): string => `${count}${mayContinue && count > 0 ? '+' : ''}`

    const switchTab = (next: ScoutDetailTab): void => {
        captureScoutAction({
            actionType: 'switch_detail_tab',
            surface: 'scout_detail',
            skillName,
            extra: { filter: next },
        })
        setScoutDetailTab(next)
    }

    // Signals hides only once a check says this scout never emitted a finding, so a failed check or
    // a failed emissions fetch never reads as "no signals". Whichever pane is open also keeps its
    // tab, so a link naming a pane this scout has none of still has a tab to select.
    const tabs = [
        {
            key: 'reports' as ScoutDetailTab,
            label: `Reports ${countLabel(touchedReportCount, olderHistoryMayExist.reports)}`,
        },
        { key: 'runs' as ScoutDetailTab, label: `Runs ${countLabel(historyRuns.length, olderHistoryMayExist.runs)}` },
        (windowEmittedCount > 0 || scoutHasSignals !== false || tab === 'signals') && {
            key: 'signals' as ScoutDetailTab,
            // The window's count stands in until the rows land, so a failed fetch is not labelled
            // zero beside a panel that says the fetch failed.
            label: `Signals ${countLabel(signalCount > 0 ? signalCount : windowEmittedCount, olderHistoryMayExist.signals)}`,
        },
        { key: 'instructions' as ScoutDetailTab, label: 'Instructions', 'data-attr': 'scout-detail-instructions-tab' },
        { key: 'told' as ScoutDetailTab, label: `Told ${toldCount}` },
        { key: 'learned' as ScoutDetailTab, label: `Learned ${learnedCount}` },
        canAccessTrials && {
            key: 'trials' as ScoutDetailTab,
            label: 'Trials',
            'data-attr': 'scout-detail-trials-tab',
        },
    ]

    const runFilterPills = <ScoutRunFilterPills skillName={skillName} />

    return (
        <div className="@container flex min-h-0 flex-1 flex-col overflow-auto">
            {/* Under the new navigation the inbox renders the scout's scene title, so the page starts with its summary. */}
            {todayRailNav ? (
                <QuillScoutDetailSummary
                    config={config}
                    rollup={rollup}
                    noteCount={toldCount}
                    learnedCount={learnedCount}
                />
            ) : (
                <ScoutDetailHeader config={config} rollup={rollup} noteCount={toldCount} learnedCount={learnedCount} />
            )}
            <ScoutDialogs config={config} />
            <ScoutAskAiComposer scoutId={config.id} skillName={skillName} scoutName={scoutDisplayName(config)} />

            <div className="flex min-w-0 flex-col gap-4 px-4 py-4">
                <ScoutAttentionBanner config={config} />

                <div className="flex flex-col gap-1">
                    {/* The right slot does not shrink. In a narrow pane it would pin over the tab
                        strip and hide the last tabs, so there the pills get their own row. */}
                    <LemonTabs
                        activeKey={tab}
                        onChange={switchTab}
                        size="small"
                        tabs={tabs}
                        rightSlot={tab === 'runs' ? runFilterPills : undefined}
                        rightSlotClassName="hidden @4xl:flex"
                    />
                    {tab === 'runs' && <div className="@4xl:hidden">{runFilterPills}</div>}
                </div>

                {tab === 'runs' ? (
                    <ScoutRunHistorySection skillName={skillName} />
                ) : tab === 'trials' && canAccessTrials ? (
                    <ScoutTrials configId={config.id} />
                ) : tab === 'signals' ? (
                    <ScoutSignalsPanel skillName={skillName} />
                ) : tab === 'instructions' ? (
                    <Suspense fallback={<LemonSkeleton className="h-64 w-full rounded" />}>
                        <ScoutInstructionsPanel config={config} />
                    </Suspense>
                ) : tab === 'told' ? (
                    <ScoutNotesPanel skillName={skillName} />
                ) : tab === 'learned' ? (
                    <ScoutLearnedPanel skillName={skillName} />
                ) : (
                    <ScoutReportsPanel skillName={skillName} />
                )}
            </div>
        </div>
    )
}

/** Navigation only: the scouts URL handler clears the selected scout, so no action is dispatched here. */
function BackToScouts(): JSX.Element {
    return (
        <LemonButton type="tertiary" size="small" icon={<IconArrowLeft />} to={urls.inbox('scouts')} className="w-fit">
            Scouts
        </LemonButton>
    )
}

/**
 * The Reports tab: the inbox reports this scout authored or edited directly via the report channel
 * (`emit_report` / `edit_report`). The window's reports come first, newest-updated first, then each
 * older page in the order the scout touched them. The list is never trimmed for length, because the
 * tab keeps it from pushing anything away, but the per-id fetch behind it is capped, so the panel
 * says how many of the tab's count it is holding.
 */
function ScoutReportsPanel({ skillName }: { skillName: string }): JSX.Element {
    const { reportRows, touchedReports, touchedReportCount, scoutReportsLoading, scoutRunsLoadedOnce, olderReports } =
        useValues(scoutDetailLogic({ skillName }))
    const { loadScoutReports } = useActions(scoutDetailLogic({ skillName }))

    if (!scoutRunsLoadedOnce || (scoutReportsLoading && reportRows.length === 0)) {
        return <LemonSkeleton className="h-12 w-full rounded" />
    }

    if (reportRows.length === 0) {
        // The runs name the reports, and a separate fetch resolves each one by id. When the runs
        // name some and none resolve, the reports were deleted or the fetch failed, so an empty
        // state would deny the count the tab above it is showing. Nothing refetches on its own
        // here: the touched set is unchanged, so its subscription doesn't fire again.
        if (touchedReports.length > 0) {
            return (
                <div className="flex items-center gap-3 rounded border border-danger bg-danger-highlight px-4 py-3.5">
                    <span className="flex-1 text-xs text-danger">
                        Couldn't load the reports this scout filed or added to. They may have been deleted, or the
                        request failed.
                    </span>
                    <LemonButton type="secondary" size="small" status="danger" onClick={() => loadScoutReports()}>
                        Retry
                    </LemonButton>
                </div>
            )
        }
        return (
            <div className="flex flex-col gap-2">
                <div className="rounded border border-dashed border-primary bg-surface-primary px-4 py-6 text-center text-sm text-muted">
                    {olderReports.exhausted
                        ? "This scout hasn't filed or added to any reports."
                        : 'No reports filed or added to in the loaded runs.'}
                </div>
                <ScoutLoadOlderButton skillName={skillName} tab="reports" />
            </div>
        )
    }

    return (
        <div className="flex flex-col gap-2">
            {/* The tab counts every report the runs name, while this list holds the ones a bounded
                by-id fetch resolved. Say so when they differ, rather than leaving the reader to
                count the cards against the tab. */}
            {!scoutReportsLoading && reportRows.length < touchedReportCount && (
                <span className="text-xs text-muted">
                    {`Showing ${reportRows.length} of ${touchedReportCount} reports.`}
                </span>
            )}
            {reportRows.map(({ report, action }) => (
                <ScoutReportCard key={report.id} report={report} action={action} />
            ))}
            <ScoutLoadOlderButton skillName={skillName} tab="reports" />
        </div>
    )
}

/**
 * The Signals tab: every finding this scout emitted, newest first. The window's emissions are fetched
 * per emitted run by `scoutDetailLogic` (keyed by skill) off the fleet's already-polled runs window,
 * and "Load older" adds older findings the same way.
 */
function ScoutSignalsPanel({ skillName }: { skillName: string }): JSX.Element {
    const { emissionRows, emissionsLoading, emissionsLoadFailed, scoutRunsLoadedOnce, olderSignals } = useValues(
        scoutDetailLogic({ skillName })
    )
    const { loadEmissions } = useActions(scoutDetailLogic({ skillName }))
    const { selectedScoutFindingId } = useValues(inboxSceneLogic)

    // "Loading" until the fleet's per-scout runs have settled once AND this scout's emissions have
    // resolved — otherwise a fresh deep-link would flash the empty state before we know the
    // emitted runs.
    const hasRows = emissionRows.length > 0
    if ((!scoutRunsLoadedOnce || emissionsLoading) && !hasRows) {
        return <LemonSkeleton className="h-12 w-full rounded" />
    }

    if (!hasRows) {
        // Every per-run emissions fetch failed while the rollup says these runs emitted, so don't
        // claim "no signals". Nothing comes back on its own: the emitted runs are unchanged, so the
        // key their subscription watches holds, and the runs poll refetches only the report links.
        if (emissionsLoadFailed) {
            return (
                <div className="flex flex-col items-center gap-2 rounded border border-dashed border-primary bg-surface-primary px-4 py-6 text-center text-sm text-muted">
                    <span>Couldn't load signals for this scout.</span>
                    <LemonButton
                        type="secondary"
                        size="small"
                        onClick={() => loadEmissions()}
                        loading={emissionsLoading}
                    >
                        Retry
                    </LemonButton>
                </div>
            )
        }
        return (
            <div className="flex flex-col gap-2">
                <div className="rounded border border-dashed border-primary bg-surface-primary px-4 py-6 text-center text-sm text-muted">
                    {olderSignals.exhausted
                        ? "This scout hasn't emitted any signals."
                        : 'No signals emitted in the loaded runs.'}
                </div>
                <ScoutLoadOlderButton skillName={skillName} tab="signals" />
            </div>
        )
    }

    // `finding_id` repeats across runs (it's a dedup trace id, not unique), so only mark the newest
    // matching emission — rows are newest-first — to keep the highlight/scroll deterministic for a
    // single shared link.
    const deepLinkedEmissionId = selectedScoutFindingId
        ? (emissionRows.find(({ emission }) => emission.finding_id === selectedScoutFindingId)?.emission.id ?? null)
        : null

    return (
        <div className="flex flex-col gap-2">
            {emissionRows.map(({ emission, run, report }) => (
                <ScoutEmissionCard
                    key={emission.id}
                    skillName={skillName}
                    emission={emission}
                    run={run}
                    report={report}
                    isDeepLinked={emission.id === deepLinkedEmissionId}
                />
            ))}
            <ScoutLoadOlderButton skillName={skillName} tab="signals" />
        </div>
    )
}
