import { LemonTag, Tooltip } from '@posthog/lemon-ui'

import type { SignalScoutConfigApi as SignalScoutConfig } from 'products/signals/frontend/generated/api.schemas'

/** The server decides with the check that bills the run, so an edited copy reads as billed. */
export function ScoutRunBillingBadge({ config }: { config: SignalScoutConfig }): JSX.Element | null {
    if (config.run_billing !== 'included') {
        return null
    }
    return (
        <Tooltip title="PostHog runs this scout at no charge, so pausing it doesn't lower your costs. If you edit it, its runs are charged like a custom scout's.">
            <LemonTag type="success" size="small">
                No charge
            </LemonTag>
        </Tooltip>
    )
}
