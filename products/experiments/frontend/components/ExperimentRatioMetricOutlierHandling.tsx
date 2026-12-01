import { LemonLabel } from 'lib/lemon-ui/LemonLabel'

import { SceneSection } from '~/layout/scenes/components/SceneSection'
import {
    ExperimentMetric,
    ExperimentMetricOutlierHandling as ExperimentMetricOutlierHandlingConfig,
    ExperimentRatioMetric,
} from '~/queries/schema/schema-general'

import { DESCRIPTION, OutlierHandlingControls } from './OutlierHandlingControls'

// When no bounds are set, drop the whole config so the metric stays clean (and its
// fingerprint unchanged). ignore_zeros only matters alongside an upper bound.
function normalizeOutlierHandling(
    config: ExperimentMetricOutlierHandlingConfig
): ExperimentMetricOutlierHandlingConfig | undefined {
    if (config.lower_bound_percentile === undefined && config.upper_bound_percentile === undefined) {
        return undefined
    }
    return config
}

export function ExperimentRatioMetricOutlierHandling({
    metric,
    handleSetMetric,
}: {
    metric: ExperimentRatioMetric
    handleSetMetric: (newMetric: ExperimentMetric) => void
}): JSX.Element {
    return (
        <SceneSection
            title="Outlier handling"
            titleHelper={
                <>
                    Prevent outliers from skewing results by capping the numerator and denominator independently. There
                    is no per-user ratio to cap, so each component is winsorized on its own.
                </>
            }
            description={<p className="text-muted text-xs -mb-1">{DESCRIPTION}</p>}
        >
            <div className="flex flex-col gap-4">
                <div className="flex flex-col gap-2">
                    <LemonLabel>Numerator</LemonLabel>
                    <OutlierHandlingControls
                        value={metric.numerator_outlier_handling ?? {}}
                        onChange={(next) =>
                            handleSetMetric({ ...metric, numerator_outlier_handling: normalizeOutlierHandling(next) })
                        }
                    />
                </div>
                <div className="flex flex-col gap-2">
                    <LemonLabel>Denominator</LemonLabel>
                    <OutlierHandlingControls
                        value={metric.denominator_outlier_handling ?? {}}
                        onChange={(next) =>
                            handleSetMetric({ ...metric, denominator_outlier_handling: normalizeOutlierHandling(next) })
                        }
                    />
                </div>
            </div>
        </SceneSection>
    )
}
