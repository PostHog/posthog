// PROTOTYPE (throwaway). Variant C, "Activity-first": answers "did it send and did it work?" first. A compact
// health bar, then a filterable stream of every sent email and run with an inspector on the right. With no data
// the stream starts with an inline test-send composer.
import { ActivityStream } from './ActivityStream'
import { FirstSendStream } from './FirstSendStream'
import { JumpBar } from './JumpBar'
import { SummaryBar } from './SummaryBar'

export function VariantC({ empty }: { empty: boolean }): JSX.Element {
    if (empty) {
        return <FirstSendStream />
    }
    return (
        <div className="flex flex-col gap-3">
            <SummaryBar />
            <JumpBar />
            <ActivityStream />
        </div>
    )
}
