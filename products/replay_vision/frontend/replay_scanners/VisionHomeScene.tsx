import { useValues } from 'kea'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { ProductKey } from '~/queries/schema/schema-general'

import { IngestionLimitBanner } from '../components/IngestionLimitBanner'
import { RecordingsBlockBanner } from '../components/RecordingsBlockBanner'
import { ReplayVisionFeedbackButton } from '../components/ReplayVisionFeedbackButton'
import { replayVisionEmptyState } from '../emptyState/replayVisionEmptyState'
import { CreateScannerButton } from './components/CreateScannerButton'
import { FieldGuideBanner } from './components/FieldGuideBanner'
import { HighlightFeedHeader } from './components/HighlightFeedHeader'
import { HighlightFeedTab } from './components/HighlightFeedTab'
import { QuillCreateScannerButton } from './components/QuillCreateScannerButton'
import { VisionScannerRail } from './components/VisionScannerRail'
import { highlightFeedLogic } from './highlightFeedLogic'
import { visionHomeSceneLogic } from './visionHomeSceneLogic'

export const scene: SceneExport = {
    component: VisionHomeScene,
    logic: visionHomeSceneLogic,
    productKey: ProductKey.REPLAY_VISION,
    emptyState: replayVisionEmptyState,
}

export function VisionHomeScene(): JSX.Element {
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const { emptyReason, feedItems } = useValues(highlightFeedLogic)

    return (
        // Past this width the three feed columns grow cards taller than the screen, so the page stops widening.
        <SceneContent className="mx-auto w-full max-w-[112rem]">
            <SceneTitleSection
                name="Replay vision"
                description="Set up AI scanners that automatically analyze new session recordings as they come in. Each result emits a queryable event."
                resourceType={{ type: 'replay_vision' }}
                actions={
                    <>
                        <ReplayVisionFeedbackButton />
                        {todayRailNav ? (
                            <QuillCreateScannerButton acceptedLabel="New scanner" dataAttr="vision-scanner-create" />
                        ) : (
                            <CreateScannerButton acceptedLabel="New scanner" dataAttr="vision-scanner-create" />
                        )}
                    </>
                }
            />

            <IngestionLimitBanner />
            {/* An empty feed already explains a recordings block in its own note, so the banner would repeat it. */}
            {!(feedItems?.length === 0 && (emptyReason === 'replay-off' || emptyReason === 'no-recordings')) && (
                <RecordingsBlockBanner />
            )}
            <FieldGuideBanner />

            {/* One grid, so the two headings share a row and the rail's cards start level with the highlight cards.
                Below lg it is one column in source order: the rail, then the feed. */}
            <div className="grid grid-cols-1 gap-x-6 gap-y-4 lg:grid-cols-[16rem_auto_minmax(0,1fr)]">
                <div
                    aria-hidden
                    className="hidden w-px bg-border-primary lg:col-start-2 lg:row-span-2 lg:row-start-1 lg:block"
                />
                <VisionScannerRail
                    headingClassName="lg:col-start-1 lg:row-start-1 lg:self-center"
                    listClassName="lg:col-start-1 lg:row-start-2"
                />
                {/* The empty state explains the feed on its own, and a project without scanners has nothing to filter. */}
                {!(emptyReason === 'no-scanners' && !feedItems?.length) && (
                    <HighlightFeedHeader className="lg:col-start-3 lg:row-start-1" />
                )}
                <div className="min-w-0 lg:col-start-3 lg:row-start-2">
                    <HighlightFeedTab />
                </div>
            </div>
        </SceneContent>
    )
}
