import { PeekOverlay } from '../peek/PeekOverlay'
// PROTOTYPE (throwaway): the revamped hub. Toolbar, chart and Messaging health, every message, then insights.
// `look` picks the A1 (editorial) or A2 (visual signals) treatment of the table and insights.
import { NewMenu } from '../shared/NewMenu'
import { PrototypeStateProvider } from '../shared/PrototypeState'
import { FunnelCard } from './FunnelCard'
import { HealthCard } from './HealthCard'
import { HubEmpty } from './HubEmpty'
import { InsightsEditorial } from './InsightsEditorial'
import { InsightsSignals } from './InsightsSignals'
import { HubLook, MessagesTable } from './MessagesTable'
import { Toolbar } from './Toolbar'

export function Hub({ look, empty }: { look: HubLook; empty: boolean }): JSX.Element {
    return (
        <PrototypeStateProvider>
            {empty ? (
                <div className="flex flex-col gap-4">
                    <div className="flex justify-end">
                        <NewMenu />
                    </div>
                    <HubEmpty />
                </div>
            ) : (
                <div className="flex flex-col gap-4" data-attr={`messaging-hub-${look}`}>
                    <Toolbar />
                    <div className="grid gap-4 @min-[64rem]/main-content:grid-cols-[minmax(0,7fr)_minmax(0,3fr)]">
                        <FunnelCard />
                        <HealthCard />
                    </div>
                    <MessagesTable look={look} />
                    {look === 'editorial' ? <InsightsEditorial /> : <InsightsSignals />}
                    <PeekOverlay />
                </div>
            )}
        </PrototypeStateProvider>
    )
}
