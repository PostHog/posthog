// PROTOTYPE (throwaway): Variant A, Impact & Performance Hub. The funnel and senders on top, what needs
// attention next, then every message ranked, then what worked and what people did after clicking.
import { AnomalyList } from '../shared/AnomalyList'
import { ControlsBar } from '../shared/ControlsBar'
import { InspectorSlideOver } from '../shared/InspectorSlideOver'
import { NewMenu } from '../shared/NewMenu'
import { ProjectFunnelCard } from '../shared/ProjectFunnelCard'
import { PrototypeStateProvider } from '../shared/PrototypeState'
import { ReplayVisionPanel } from '../shared/ReplayVisionPanel'
import { SenderCard } from '../shared/SenderCard'
import { TopPerformers } from '../shared/TopPerformers'
import { HubEmpty } from './HubEmpty'
import { MessagesTable } from './MessagesTable'

export function VariantA({ empty }: { empty: boolean }): JSX.Element {
    return (
        <PrototypeStateProvider>
            <div className="flex flex-col gap-4">
                {empty ? (
                    <>
                        <div className="flex items-center">
                            <div className="ml-auto">
                                <NewMenu />
                            </div>
                        </div>
                        <HubEmpty />
                    </>
                ) : (
                    <>
                        <ControlsBar>
                            <NewMenu />
                        </ControlsBar>
                        <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-[minmax(0,7fr)_minmax(0,3fr)]">
                            <ProjectFunnelCard />
                            <SenderCard />
                        </div>
                        <AnomalyList layout="strip" />
                        <MessagesTable />
                        <div className="grid gap-4 @min-[56rem]/main-content:grid-cols-2">
                            <TopPerformers title="Best performers and activation lift" />
                            <ReplayVisionPanel />
                        </div>
                    </>
                )}
            </div>
            <InspectorSlideOver />
        </PrototypeStateProvider>
    )
}
