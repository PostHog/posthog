import { TZLabel } from 'lib/components/TZLabel'

import type { ScoutSpendLimit } from '../../../utils/scoutSpendLimit'

/** When a scout at its spend limit can run again, as an estimate, since a run in progress can still add cost. */
export function ScoutSpendLimitResumeTime({ limit }: { limit: ScoutSpendLimit }): JSX.Element | null {
    if (!limit.reached || !limit.resumesAt) {
        return null
    }
    return (
        <span>
            <span>Runs can start again on about </span>
            <TZLabel time={limit.resumesAt} timestampStyle="absolute" formatDate="MMMM D [at]" formatTime="HH:mm" />
            <span>.</span>
        </span>
    )
}
