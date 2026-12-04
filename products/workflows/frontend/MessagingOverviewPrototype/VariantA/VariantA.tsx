// PROTOTYPE (throwaway). Variant A, "Command center": status strip, reconciled KPIs, one table of every sent
// email, and deep links. With no data it becomes a goal-first launchpad.
import { CommandCenterLaunchpad } from './CommandCenterLaunchpad'
import { DeepLinks } from './DeepLinks'
import { KpiStrip } from './KpiStrip'
import { RecentSentEmails } from './RecentSentEmails'
import { StatusStrip } from './StatusStrip'

export function VariantA({ empty }: { empty: boolean }): JSX.Element {
    if (empty) {
        return <CommandCenterLaunchpad />
    }
    return (
        <div className="flex flex-col gap-6">
            <StatusStrip />
            <KpiStrip />
            <RecentSentEmails />
            <DeepLinks />
        </div>
    )
}
