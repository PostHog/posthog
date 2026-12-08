import { deepEqual as equal } from 'fast-equals'

import { LemonTag } from 'lib/lemon-ui/LemonTag'

import {
    isExperimentFunnelMetric,
    isExperimentMeanMetric,
    isExperimentQuantileMetric,
    isExperimentRatioMetric,
} from '~/queries/schema/schema-general'
import { ExperimentMetric } from '~/queries/schema/schema-general'

import {
    formatMetricTypeName,
    formatQuantileLevel,
    getDefaultMetricTitle,
} from 'products/experiments/frontend/components/MetricsView/shared/utils'

const getOutlierHandlingChanges = (metricBefore: ExperimentMetric, metricAfter: ExperimentMetric): string | null => {
    // bail if it's a metric type change
    if (!isExperimentMeanMetric(metricBefore) || !isExperimentMeanMetric(metricAfter)) {
        return null
    }

    // check if the outlier handling was removed completely
    if (
        metricBefore.upper_bound_percentile &&
        !metricAfter.upper_bound_percentile &&
        metricBefore.lower_bound_percentile &&
        !metricAfter.lower_bound_percentile
    ) {
        return 'removed the outlier handling lower and upper bounds'
    }

    // check if the lower bound was removed
    if (metricBefore.lower_bound_percentile && !metricAfter.lower_bound_percentile) {
        return 'removed the outlier handling lower bound percentile'
    }

    // check if the upper bound was removed
    if (metricBefore.upper_bound_percentile && !metricAfter.upper_bound_percentile) {
        return 'removed the outlier handling upper bound percentile'
    }

    // check if the outlier handling was added completely
    if (
        !metricBefore.upper_bound_percentile &&
        !metricBefore.lower_bound_percentile &&
        metricAfter.upper_bound_percentile &&
        metricAfter.lower_bound_percentile
    ) {
        return `set the outlier handling lower bound percentile to ${metricAfter.lower_bound_percentile} and upper bound percentile to ${metricAfter.upper_bound_percentile}`
    }

    // check if ONLY the lower bound was changed
    if (
        !metricBefore.upper_bound_percentile &&
        metricBefore.lower_bound_percentile &&
        !metricAfter.upper_bound_percentile &&
        metricAfter.lower_bound_percentile
    ) {
        return `set the outlier handling lower bound percentile to ${metricAfter.lower_bound_percentile}`
    }

    // check if ONLY the upper bound was changed
    if (
        metricBefore.upper_bound_percentile &&
        !metricBefore.lower_bound_percentile &&
        metricAfter.upper_bound_percentile &&
        !metricAfter.lower_bound_percentile
    ) {
        return `set the outlier handling upper bound percentile to ${metricAfter.upper_bound_percentile}`
    }

    return null
}

const removeFingerprint = ({ fingerprint, ...metric }: ExperimentMetric): ExperimentMetric => metric

const getRatioChanges = (metricBefore: ExperimentMetric, metricAfter: ExperimentMetric): string | null => {
    // bail if it's a metric type change
    if (!isExperimentRatioMetric(metricBefore) || !isExperimentRatioMetric(metricAfter)) {
        return null
    }

    // check if both numerator and denominator were changed
    if (
        !equal(metricBefore.numerator, metricAfter.numerator) &&
        !equal(metricBefore.denominator, metricAfter.denominator)
    ) {
        return `changed the numerator and denominator`
    }

    // check if the numerator was changed
    if (!equal(metricBefore.numerator, metricAfter.numerator)) {
        return `changed the numerator`
    }

    // check if the denominator was changed
    if (!equal(metricBefore.denominator, metricAfter.denominator)) {
        return `changed the denominator`
    }

    // check if outlier handling was changed for either component
    if (!equal(metricBefore.numerator_outlier_handling, metricAfter.numerator_outlier_handling)) {
        return `changed the numerator outlier handling`
    }
    if (!equal(metricBefore.denominator_outlier_handling, metricAfter.denominator_outlier_handling)) {
        return `changed the denominator outlier handling`
    }

    return null
}
const getQuantileChanges = (metricBefore: ExperimentMetric, metricAfter: ExperimentMetric): string[] => {
    if (!isExperimentQuantileMetric(metricBefore) || !isExperimentQuantileMetric(metricAfter)) {
        return []
    }
    const changes: string[] = []
    if (metricBefore.quantile !== metricAfter.quantile) {
        changes.push(`set the percentile to ${formatQuantileLevel(metricAfter.quantile)}`)
    }
    if (!equal(metricBefore.source, metricAfter.source)) {
        changes.push(`changed the source event`)
    }
    return changes
}

export const getMetricChanges = (
    before: ExperimentMetric[],
    after: ExperimentMetric[]
): string | JSX.Element | (string | JSX.Element)[] | null => {
    if (after.length > before.length) {
        return 'added a metric to'
    }
    if (after.length < before.length) {
        return 'removed a metric from'
    }

    /**
     * There could only be one metric that was changed. The server restamps the `fingerprint` of every metric when
     * an experiment setting changes, so a metric counts as changed only when it differs without its fingerprint.
     * The metric `uuid` pairs the two versions of the changed metric.
     */
    const isUnchanged = (metric: ExperimentMetric, others: ExperimentMetric[]): boolean =>
        others.some((other) => equal(removeFingerprint(other), removeFingerprint(metric)))
    const metricAfter = after.find((afterMetric) => !isUnchanged(afterMetric, before))
    const metricBefore =
        (metricAfter?.uuid && before.find((beforeMetric) => beforeMetric.uuid === metricAfter.uuid)) ||
        before.find((beforeMetric) => !isUnchanged(beforeMetric, after))

    if (!metricAfter || !metricBefore) {
        return null
    }

    const changes: (string | JSX.Element)[] = []
    // check if the metric type was changed:
    if (metricAfter.metric_type !== metricBefore.metric_type) {
        changes.push(
            <span>
                changed the type from <LemonTag>{formatMetricTypeName(metricBefore.metric_type)}</LemonTag> to{' '}
                <LemonTag>{formatMetricTypeName(metricAfter.metric_type)}</LemonTag>
            </span>
        )
    }

    // check if the goal was changed
    if (metricAfter.goal !== metricBefore.goal) {
        changes.push(
            <span>
                set the goal <span className="italic">{metricAfter.goal}</span>
            </span>
        )
    }

    // check if conversion window was removed (reset to default)
    if (metricBefore.conversion_window && !metricAfter.conversion_window) {
        changes.push('set the conversion window to the experiment duration')
    }
    if (
        metricAfter.conversion_window &&
        (metricBefore.conversion_window !== metricAfter.conversion_window ||
            metricBefore.conversion_window_unit !== metricAfter.conversion_window_unit)
    ) {
        changes.push(
            `set the conversion window to ${metricAfter.conversion_window} ${metricAfter.conversion_window_unit}`
        )
    }

    // check if the step order was changed for funnel metrics
    if (
        isExperimentFunnelMetric(metricBefore) &&
        isExperimentFunnelMetric(metricAfter) &&
        metricBefore.funnel_order_type !== metricAfter.funnel_order_type
    ) {
        changes.push(`set the step order to ${metricAfter.funnel_order_type}`)
    }

    // check if the outlier handling was changed for mean metrics
    const outlierHandlingChanges = getOutlierHandlingChanges(metricBefore, metricAfter)
    if (outlierHandlingChanges) {
        changes.push(outlierHandlingChanges)
    }

    // check if the series was changed for funnel metrics
    if (
        isExperimentFunnelMetric(metricBefore) &&
        isExperimentFunnelMetric(metricAfter) &&
        !equal(metricBefore.series, metricAfter.series)
    ) {
        changes.push(`changed the funnel series`)
    }

    // check if the source event was changed for mean metrics
    if (
        isExperimentMeanMetric(metricBefore) &&
        isExperimentMeanMetric(metricAfter) &&
        !equal(metricBefore.source, metricAfter.source)
    ) {
        changes.push(`changed the source event`)
    }

    changes.push(...getQuantileChanges(metricBefore, metricAfter))

    // check numerator and denominator changes for ratio metrics
    const ratioChanges = getRatioChanges(metricBefore, metricAfter)
    if (ratioChanges) {
        changes.push(ratioChanges)
    }

    if (changes.length === 0) {
        return (
            <span>
                changed the metric <LemonTag>{metricBefore.name || getDefaultMetricTitle(metricBefore)}</LemonTag>
            </span>
        )
    }

    /**
     * let's add a way to identify which metric was changed
     * appending the name or series identifier to the last change
     */
    return [
        ...changes.slice(0, -1),
        <>
            {changes.at(-1)}&nbsp;
            <span>
                for the metric <LemonTag>{metricBefore.name || getDefaultMetricTitle(metricBefore)}</LemonTag>
            </span>
        </>,
    ]
}
