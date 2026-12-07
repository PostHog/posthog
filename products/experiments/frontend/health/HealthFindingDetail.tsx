import type { ReactNode } from 'react'

import type { ExperimentExposureQueryResponse } from '~/queries/schema/schema-general'

import { HealthCheckDataEnd } from './HealthCheckDataEnd'
import { HealthCheckReadSection } from './HealthCheckReadSection'
import { HealthCheckRuleSection } from './HealthCheckRuleSection'
import { HealthFindingDailyChart } from './HealthFindingDailyChart'
import { HealthFindingFixes } from './HealthFindingFixes'
import { HealthFindingRating } from './HealthFindingRating'
import type { HealthPanelCheck } from './healthPanelChecks'
import type { HealthPanelFinding } from './healthPanelFindings'
import { HealthPanelSection } from './HealthPanelSection'
import { healthFindingKey } from './healthPanelSelection'
import { useHealthFindingReporting } from './useHealthFindingReporting'

export function HealthFindingDetail({
    finding,
    check,
    splitCheck,
    units,
    exposures,
    isOutOfDate,
    pager,
    onActedOn,
}: {
    finding: HealthPanelFinding
    /** The check that reported the finding. Missing on an exposure answer cached before findings named their check. */
    check: HealthPanelCheck | null
    splitCheck: HealthPanelCheck | undefined
    units: string
    exposures: ExperimentExposureQueryResponse | null
    isOutOfDate: boolean
    pager?: ReactNode
    onActedOn?: () => void
}): JSX.Element {
    const { reportActedOn, reportRated, reportNoteSent } = useHealthFindingReporting({
        code: finding.code,
        subcode: finding.subcode ?? undefined,
        severity: finding.severity,
        reason: finding.reason ?? undefined,
    })
    const asOf = check?.as_of ?? null

    return (
        <div className="flex flex-col gap-6" data-attr="experiment-health-finding-detail">
            <div className="flex flex-col gap-1">
                <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-2">
                    <h3 className="m-0 min-w-0 text-xl font-semibold">{finding.title}</h3>
                    {pager}
                </div>
                {asOf && (
                    <HealthCheckDataEnd asOf={asOf} isOutOfDate={isOutOfDate} className="text-xs text-secondary" />
                )}
            </div>
            <HealthPanelSection title="What we found">
                <p className="m-0 max-w-prose whitespace-pre-line">{finding.detail}</p>
                {/* The panel keeps this detail mounted when the reader picks another finding. The key starts a new
                    answer for each finding, so that one finding's answer never shows on another. */}
                <HealthFindingRating key={healthFindingKey(finding)} onRate={reportRated} onNoteSent={reportNoteSent} />
            </HealthPanelSection>
            {finding.actions.length > 0 && (
                <HealthFindingFixes
                    actions={finding.actions}
                    evidence={finding.evidence}
                    onActedOn={(actionKind) => {
                        reportActedOn(actionKind)
                        onActedOn?.()
                    }}
                />
            )}
            {check && (
                <div className="mt-6 flex flex-col gap-6">
                    <HealthCheckReadSection
                        check={check}
                        units={units}
                        exposures={exposures}
                        chart={
                            <HealthFindingDailyChart
                                finding={finding}
                                splitCheck={splitCheck}
                                exposures={exposures}
                                units={units}
                            />
                        }
                    />
                    <HealthCheckRuleSection check={check} units={units} />
                </div>
            )}
        </div>
    )
}
