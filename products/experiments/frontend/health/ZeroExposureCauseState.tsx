import { LemonButton } from '@posthog/lemon-ui'

import type { ExperimentExposureQueryResponse } from '~/queries/schema/schema-general'

import type { ExperimentHealthFindingActionKind } from './experimentHealthFindingEvents'
import { HealthFindingActionButton } from './HealthFindingActionButton'
import { HealthFindingSeverityIcon } from './HealthFindingSeverityIcon'
import type { HealthPanelFinding } from './healthPanelFindings'
import { zeroExposureCauseFact, zeroExposureCauseLabel } from './zeroExposureCause'

export function ZeroExposureCauseState({
    cause,
    exposures,
    onActedOn,
    onShowWhy,
}: {
    cause: HealthPanelFinding
    exposures: ExperimentExposureQueryResponse | null | undefined
    onActedOn: (actionKind: ExperimentHealthFindingActionKind) => void
    onShowWhy: () => void
}): JSX.Element {
    const fact = zeroExposureCauseFact(cause, exposures)
    const fix = cause.actions[0]

    return (
        <div className="flex h-[200px] items-center justify-center rounded border">
            <div className="flex flex-col items-center gap-2 text-center">
                <span className="flex text-3xl">
                    <HealthFindingSeverityIcon severity={cause.severity} />
                </span>
                <div className="text-md font-semibold leading-tight">{zeroExposureCauseLabel(cause)}</div>
                {fact && <div className="text-sm text-secondary">{fact}</div>}
                <div className="mt-2 flex justify-center gap-2">
                    {fix && (
                        <HealthFindingActionButton
                            actionKind={fix}
                            evidence={cause.evidence}
                            onClick={() => onActedOn(fix)}
                        />
                    )}
                    <LemonButton
                        size="small"
                        type="secondary"
                        onClick={onShowWhy}
                        data-attr="experiment-exposures-zero-cause-why"
                    >
                        Why
                    </LemonButton>
                </div>
            </div>
        </div>
    )
}
