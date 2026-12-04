// PROTOTYPE (throwaway): Variant B, Master-Detail Message Studio. Message cards on the left, the chosen
// message always open on the right. No rail: senders fold into one header pill.
import { GROUPS } from '../prototypeData'
import { ControlsBar, GoalPicker } from '../shared/ControlsBar'
import { MessageInspector } from '../shared/MessageInspector'
import { NewMenu } from '../shared/NewMenu'
import { PrototypeStateProvider, usePrototypeState } from '../shared/PrototypeState'
import { SenderPill } from '../shared/SenderPill'
import { InsightsBar } from './InsightsBar'
import { MessageCard } from './MessageCard'
import { StudioEmpty } from './StudioEmpty'

function Studio(): JSX.Element {
    const { visible, selected } = usePrototypeState()
    return (
        <div className="grid items-start gap-4 @min-[64rem]/main-content:grid-cols-2">
            <div className="flex min-w-0 flex-col gap-4">
                {GROUPS.map((group) => {
                    const items = visible.filter((m) => m.group === group.value)
                    if (items.length === 0) {
                        return null
                    }
                    return (
                        <section key={group.value} className="flex flex-col gap-2">
                            <h3 className="m-0 text-xs font-semibold uppercase tracking-wide text-tertiary">
                                {group.label} · {items.length}
                            </h3>
                            {items.map((m) => (
                                <MessageCard key={m.id} message={m} />
                            ))}
                        </section>
                    )
                })}
                {visible.length === 0 && <p className="text-sm text-tertiary">No messages match these filters.</p>}
            </div>
            <aside className="@container/inspector sticky top-4 max-h-[calc(100vh-6rem)] min-w-0 overflow-y-auto rounded-lg border bg-surface-primary p-5">
                {selected ? (
                    <MessageInspector message={selected} />
                ) : (
                    <p className="m-0 text-sm text-tertiary">Pick a message to see its preview, funnel and replays.</p>
                )}
            </aside>
        </div>
    )
}

export function VariantB({ empty }: { empty: boolean }): JSX.Element {
    return (
        <PrototypeStateProvider initialSelectedId={empty ? null : 'm-magic'}>
            <div className="flex flex-col gap-4">
                {empty ? (
                    <>
                        <div className="flex items-center gap-2">
                            <GoalPicker />
                            <div className="ml-auto">
                                <NewMenu />
                            </div>
                        </div>
                        <StudioEmpty />
                    </>
                ) : (
                    <>
                        <ControlsBar>
                            <SenderPill />
                            <NewMenu />
                        </ControlsBar>
                        <InsightsBar />
                        <Studio />
                    </>
                )}
            </div>
        </PrototypeStateProvider>
    )
}
