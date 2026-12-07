import type { ExperimentExposureQueryResponse } from '~/queries/schema/schema-general'

import { HealthCheckDataEnd } from './HealthCheckDataEnd'
import { HealthCheckReadSection } from './HealthCheckReadSection'
import { HealthCheckRuleSection } from './HealthCheckRuleSection'
import { healthCheckStatusText } from './healthCheckStatusDisplay'
import type { ListedHealthCheck } from './healthPanelChecks'
import { HealthPanelSection } from './HealthPanelSection'

export function HealthCheckDetail({
    check,
    units,
    exposures,
    isOutOfDate,
}: {
    check: ListedHealthCheck
    units: string
    exposures: ExperimentExposureQueryResponse | null
    isOutOfDate: boolean
}): JSX.Element {
    return (
        <div className="flex flex-col gap-6" data-attr="experiment-health-check-detail">
            <div className="flex flex-col gap-1">
                <h3 className="m-0 text-xl font-semibold">{check.name}</h3>
                <span className="flex flex-wrap items-center gap-1 text-xs text-secondary">
                    <span>{healthCheckStatusText(check)}</span>
                    {check.as_of && (
                        <>
                            <span>·</span>
                            <HealthCheckDataEnd asOf={check.as_of} isOutOfDate={isOutOfDate} />
                        </>
                    )}
                </span>
            </div>
            {check.description && (
                <HealthPanelSection title="What it looks for">
                    <p className="m-0 max-w-prose">{check.description}</p>
                </HealthPanelSection>
            )}
            <HealthCheckReadSection check={check} units={units} exposures={exposures} />
            <HealthCheckRuleSection check={check} units={units} />
        </div>
    )
}
