import { Tooltip } from '@posthog/lemon-ui'

import { SceneSection } from '~/layout/scenes/components/SceneSection'
import { ExperimentMeanMetric, ExperimentMetric } from '~/queries/schema/schema-general'

import { isMetricThresholdSet } from './ExperimentMetricThreshold'
import { DESCRIPTION, OutlierHandlingControls } from './OutlierHandlingControls'

export function ExperimentMetricOutlierHandling({
    metric,
    handleSetMetric,
}: {
    metric: ExperimentMeanMetric
    handleSetMetric: (newMetric: ExperimentMetric) => void
}): JSX.Element {
    /**
     * Winsorization caps continuous outliers, which is meaningless once a threshold
     * collapses the metric into a binary outcome.
     */
    const disabledByThreshold = isMetricThresholdSet(metric)

    return (
        <SceneSection
            title="Outlier handling"
            titleHelper={<>Prevent outliers from skewing results by capping the lower and upper bounds of a metric.</>}
            description={
                <p className="text-muted text-xs -mb-1">
                    {disabledByThreshold ? 'Not available when a threshold is set.' : DESCRIPTION}
                </p>
            }
        >
            <Tooltip
                title={disabledByThreshold ? 'Outlier handling is not available when a threshold is set.' : undefined}
            >
                <div>
                    <OutlierHandlingControls
                        disabled={disabledByThreshold}
                        value={{
                            lower_bound_percentile: metric.lower_bound_percentile,
                            upper_bound_percentile: metric.upper_bound_percentile,
                            ignore_zeros: metric.ignore_zeros,
                        }}
                        onChange={(next) => handleSetMetric({ ...metric, ...next })}
                    />
                </div>
            </Tooltip>
        </SceneSection>
    )
}
