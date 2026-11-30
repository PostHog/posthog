import { useActions, useValues } from 'kea'
import { Suspense, useEffect } from 'react'

import { LemonBanner, LemonButton, LemonSwitch, LemonTag, Spinner, Tooltip } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonTabs } from 'lib/lemon-ui/LemonTabs'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { useAttachedLogic } from 'lib/logic/scenes/useAttachedLogic'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { ProductKey } from '~/queries/schema/schema-general'

import { IngestionLimitBanner } from '../components/IngestionLimitBanner'
import { RecordingsBlockBanner } from '../components/RecordingsBlockBanner'
import { ReplayVisionFeedbackButton } from '../components/ReplayVisionFeedbackButton'
import { replayRecordingsLogic } from '../logics/replayRecordingsLogic'
import { visionQuotaLogic } from '../logics/visionQuotaLogic'
import { getReplayVisionEditDisabledReason } from '../utils/accessControl'
import { formatCreditsRange } from '../utils/credits'
import { quotaBannerState } from '../utils/quotaProjection'
import { ScannerObservationsTable } from './components/ScannerObservationsTable'
import { ScannerPageMoreMenu } from './components/ScannerPageMoreMenu'
import { ScannerStatusLabel } from './components/ScannerStatusLabel'
import { ScannerStatusNote } from './components/ScannerStatusNote'
import { replayScannerLogic } from './replayScannerLogic'
import { ReplayScannerTab, replayScannerSceneLogic } from './replayScannerSceneLogic'
import { scanDrought } from './scanDrought'
import { scannerEditUrl } from './scannerEditorSceneLogic'
import { scannerObservationStatsLogic } from './scannerObservationStatsLogic'
import { scannerStatus } from './scannerStatus'
import { scannerStatusDetail } from './scannerStatusDetail'
import type { ReplayScanner } from './types'

const ScannerAlertsTab = lazyWithRetry(() =>
    import('./components/ScannerAlertsTab').then((module) => ({ default: module.ScannerAlertsTab }))
)
const ScannerScanTab = lazyWithRetry(() =>
    import('./components/ScannerScanTab').then((module) => ({ default: module.ScannerScanTab }))
)
const VariantsTab = lazyWithRetry(() =>
    import('./components/variants/VariantsTab').then((module) => ({ default: module.VariantsTab }))
)
const ScannerScoutsTab = lazyWithRetry(() =>
    import('./components/ScannerScoutsTab').then((module) => ({ default: module.ScannerScoutsTab }))
)

export const scene: SceneExport = {
    component: ReplayScannerSceneComponent,
    logic: replayScannerSceneLogic,
    productKey: ProductKey.REPLAY_VISION,
}

export function ReplayScannerSceneComponent(): JSX.Element {
    const { scannerId, activeTab, defaultTab } = useValues(replayScannerSceneLogic)
    const { setActiveTab, setDefaultTab } = useActions(replayScannerSceneLogic)

    const scannerLogic = replayScannerLogic({ id: scannerId })
    useAttachedLogic(scannerLogic, replayScannerSceneLogic)
    // Keeps the in-flight poll and its grace window alive on tabs that never read the stats.
    useAttachedLogic(scannerObservationStatsLogic({ id: scannerId }), replayScannerSceneLogic)

    const { scanner, scannerLoading, togglingEnabled } = useValues(scannerLogic)
    const { observationStatsApi } = useValues(scannerObservationStatsLogic({ id: scannerId }))
    const { toggleEnabled, setStatusPolling, refreshScannerStatus } = useActions(scannerLogic)
    const { quota } = useValues(visionQuotaLogic)
    const { recordingsBlock } = useValues(replayRecordingsLogic)
    const experimentScanners = useFeatureFlag('VISION_EXPERIMENT_SCANNER')
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const isExperimentScanner = experimentScanners && scanner?.scanner_type === 'experiment'
    const loadedScannerId = scanner?.id ?? null

    // The scene logic can't see the scanner's type, so the page tells it which tab this scanner lands on.
    useEffect(() => {
        if (loadedScannerId) {
            setDefaultTab(isExperimentScanner ? ReplayScannerTab.Variants : ReplayScannerTab.Observations)
        }
    }, [loadedScannerId, isExperimentScanner, setDefaultTab])

    const quotaState = quotaBannerState(quota)
    const status = scanner
        ? scannerStatus(scanner, {
              quotaExhausted: quotaState.kind === 'exhausted',
              drought: scanDrought(scanner, observationStatsApi?.labels.version_markers ?? null, new Date()),
              recordingsBlock,
          })
        : null
    // Starting and delayed end when a sweep tick finishes, which the page only sees by refetching the scanner.
    const waitingOnSweep = status?.kind === 'starting' || status?.kind === 'delayed'
    useEffect(() => {
        setStatusPolling(waitingOnSweep)
        return () => setStatusPolling(false)
    }, [waitingOnSweep, setStatusPolling])

    if (scannerLoading || !scanner || !status) {
        return (
            <SceneContent>
                <SceneTitleSection name="Loading…" resourceType={{ type: 'replay_vision' }} />
            </SceneContent>
        )
    }

    const editDisabledReason = getReplayVisionEditDisabledReason(scanner.user_access_level)
    const editUrl = scannerEditUrl(scannerId, activeTab === defaultTab ? null : activeTab)
    const enabledSwitch = (
        <LemonSwitch
            checked={scanner.enabled}
            onChange={() => toggleEnabled()}
            loading={togglingEnabled}
            disabledReason={editDisabledReason}
            label="Enabled"
            bordered
            size="small"
            data-attr="vision-scanner-toggle-enabled"
            data-ph-capture-attribute-scanner-type={scanner.scanner_type}
            data-ph-capture-attribute-will-be-enabled={!scanner.enabled}
        />
    )

    return (
        <SceneContent>
            <SceneTitleSection
                name={scanner.name || 'Untitled scanner'}
                description={scanner.description}
                resourceType={{ type: 'replay_vision' }}
                nameSuffix={
                    <Tooltip title={scannerStatusDetail(status, quotaState.kind ? quotaState.resetsOn : null)}>
                        <span className="ml-2 cursor-default text-sm font-normal" data-attr="vision-scanner-status">
                            <ScannerStatusLabel status={status} />
                        </span>
                    </Tooltip>
                }
                actions={
                    todayRailNav ? (
                        <>
                            {enabledSwitch}
                            <Button
                                variant="primary"
                                render={<LinkPrimitive to={editDisabledReason ? undefined : editUrl} />}
                                disabledReason={editDisabledReason}
                                data-attr="vision-scanner-edit"
                                data-ph-capture-attribute-scanner-type={scanner.scanner_type}
                            >
                                Edit scanner
                            </Button>
                            <ScannerPageMoreMenu scanner={scanner} />
                            <ReplayVisionFeedbackButton />
                        </>
                    ) : (
                        <>
                            {enabledSwitch}
                            <LemonButton
                                type="primary"
                                size="small"
                                to={editUrl}
                                disabledReason={editDisabledReason}
                                data-attr="vision-scanner-edit"
                                data-ph-capture-attribute-scanner-type={scanner.scanner_type}
                            >
                                Edit scanner
                            </LemonButton>
                            <ScannerPageMoreMenu scanner={scanner} />
                            <ReplayVisionFeedbackButton />
                        </>
                    )
                }
            />

            <IngestionLimitBanner />
            <RecordingsBlockBanner />
            <QuotaBanner />
            <ScannerStatusNote scanner={scanner as ReplayScanner} status={status} onSaved={refreshScannerStatus} />

            <LemonTabs
                // Only an experiment scanner has a Variants tab, so a stale ?tab=variants falls back.
                activeKey={
                    activeTab === ReplayScannerTab.Variants && !isExperimentScanner
                        ? ReplayScannerTab.Observations
                        : activeTab
                }
                onChange={setActiveTab}
                data-attr="vision-scanner-tabs"
                tabs={[
                    ...(isExperimentScanner
                        ? [
                              {
                                  key: ReplayScannerTab.Variants,
                                  label: 'Variants',
                                  content: <VariantsTab scannerId={scannerId} />,
                              },
                          ]
                        : []),
                    {
                        key: ReplayScannerTab.Observations,
                        label: 'Observations',
                        content: <ScannerObservationsTable scannerId={scannerId} />,
                    },
                    {
                        key: ReplayScannerTab.Run,
                        label: 'Run',
                        content: <ScannerScanTab scannerId={scannerId} />,
                    },
                    {
                        key: ReplayScannerTab.Scouts,
                        label: (
                            <>
                                Scouts{' '}
                                <LemonTag type="completion" size="small" className="ml-1">
                                    Beta
                                </LemonTag>
                            </>
                        ),
                        content: <ScannerScoutsTab scannerId={scannerId} />,
                    },
                    {
                        key: ReplayScannerTab.Alerts,
                        label: 'Alerts',
                        content: <ScannerAlertsTab scannerId={scannerId} />,
                    },
                ].map((tab) => ({
                    ...tab,
                    content: <Suspense fallback={<Spinner className="m-4" />}>{tab.content}</Suspense>,
                }))}
            />
        </SceneContent>
    )
}

// Assumes block-only overage policy; revisit when `usage_based` ships so we don't scare metered orgs.
function QuotaBanner(): JSX.Element | null {
    const { quota, onFreePlan } = useValues(visionQuotaLogic)
    const state = quotaBannerState(quota)
    if (!state.kind) {
        return null
    }
    return (
        <LemonBanner type="warning">
            {state.kind === 'exhausted'
                ? `${
                      onFreePlan ? 'Free credits used up' : 'Spend limit reached'
                  }: ${formatCreditsRange(state.quota.credits_used, state.quota.credit_limit ?? 0)}. New observations are paused until ${state.resetsOn}.`
                : onFreePlan
                  ? `You've used ${Math.round(state.quota.credits_used).toLocaleString('en-US')} of your ${Math.round(state.quota.credit_limit ?? 0).toLocaleString('en-US')} free credits this billing period. New observations will pause once they run out. Resets ${state.resetsOn}.`
                  : `You've used ${formatCreditsRange(state.quota.credits_used, state.quota.credit_limit ?? 0)} this billing period. New observations will pause once you hit the limit. Resets ${state.resetsOn}.`}
        </LemonBanner>
    )
}

export default ReplayScannerSceneComponent
