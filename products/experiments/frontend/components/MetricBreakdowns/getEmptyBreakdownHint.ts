import { isNullBreakdown } from 'scenes/insights/utils'

import {
    Breakdown,
    ExperimentBreakdownResult,
    ExperimentExposureCriteria,
    ExperimentMetric,
    NodeKind,
    isExperimentFunnelMetric,
} from '~/queries/schema/schema-general'

import { getActivationConfig } from 'products/experiments/frontend/exposureContract'

export function getSingleEventProperty(metric: ExperimentMetric): Breakdown['property'] | undefined {
    const breakdowns = metric.breakdownFilter?.breakdowns
    return breakdowns?.length === 1 && (breakdowns[0].type ?? 'event') === 'event' ? breakdowns[0].property : undefined
}

export function getEmptyBreakdownHint(
    metric: ExperimentMetric,
    results: ExperimentBreakdownResult[],
    exposureCriteria?: ExperimentExposureCriteria
): string | null {
    if (getSingleEventProperty(metric) === undefined || results.length !== 1) {
        return null
    }

    const { breakdown_value, baseline, variants } = results[0]
    const [value] = breakdown_value
    if (breakdown_value.length !== 1 || (!isNullBreakdown(value) && value !== '') || !variants?.length) {
        return null
    }
    if (baseline.number_of_samples === 0 && variants.every((variant) => variant.number_of_samples === 0)) {
        return null
    }

    const activation = getActivationConfig(exposureCriteria)
    const config = activation ?? exposureCriteria?.exposure_config
    if (config?.kind === NodeKind.ExperimentWarehouseNativeExposureConfig) {
        return null
    }
    if (isExperimentFunnelMetric(metric) || config?.kind === NodeKind.ActionsNode) {
        return 'Try another event property.'
    }

    const event = activation ? 'activation' : 'exposure'
    return `Check that your ${event} event includes this property.`
}
