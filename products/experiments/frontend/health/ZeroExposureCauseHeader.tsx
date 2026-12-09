import { HealthFindingSeverityIcon } from './HealthFindingSeverityIcon'
import type { HealthPanelFinding } from './healthPanelFindings'
import { zeroExposureCauseLabel } from './zeroExposureCause'

export function ZeroExposureCauseHeader({ cause }: { cause: HealthPanelFinding }): JSX.Element {
    return (
        <span className="flex min-w-0 items-center gap-1.5" data-attr="experiment-exposures-zero-cause">
            <HealthFindingSeverityIcon severity={cause.severity} />
            <span>0</span>
            <span className="text-secondary">·</span>
            <span className="truncate font-semibold">{zeroExposureCauseLabel(cause)}</span>
        </span>
    )
}
