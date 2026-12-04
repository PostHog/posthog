// PROTOTYPE (throwaway): Variant C, Insights & Pulse First. The funnel is the page, insights sit right
// under it, and messages come last.
import { AnomalyList } from '../shared/AnomalyList'
import { ControlsBar, GoalPicker } from '../shared/ControlsBar'
import { InspectorSlideOver } from '../shared/InspectorSlideOver'
import { NewMenu } from '../shared/NewMenu'
import { PrototypeStateProvider } from '../shared/PrototypeState'
import { ReplayVisionPanel } from '../shared/ReplayVisionPanel'
import { SenderPill } from '../shared/SenderPill'
import { TopPerformers } from '../shared/TopPerformers'
import { MessagesGrid } from './MessagesGrid'
import { PulseEmpty } from './PulseEmpty'
import { PulseHero } from './PulseHero'

export function VariantC({ empty }: { empty: boolean }): JSX.Element {
    return (
        <PrototypeStateProvider>
            <div className="flex flex-col gap-4">
                {empty ? (
                    <>
                        <div className="flex items-center gap-2">
                            <GoalPicker />
                            <div className="ml-auto">
                                <NewMenu />
                            </div>
                        </div>
                        <PulseEmpty />
                    </>
                ) : (
                    <>
                        <ControlsBar>
                            <SenderPill />
                            <NewMenu />
                        </ControlsBar>
                        <PulseHero />
                        <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-3">
                            <AnomalyList />
                            <TopPerformers limit={4} title="Top performers and activation lift" />
                            <ReplayVisionPanel compact title="Replay Vision pulse" />
                        </div>
                        <MessagesGrid />
                    </>
                )}
            </div>
            <InspectorSlideOver />
        </PrototypeStateProvider>
    )
}
