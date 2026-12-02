import { useActions, useValues } from 'kea'

import { LemonButton, LemonModal, Link } from '@posthog/lemon-ui'

import { IconOpenInNew } from 'lib/lemon-ui/icons'
import { LemonTag } from 'lib/lemon-ui/LemonTag'
import { MetricConversionWindow } from 'scenes/experiments/ExperimentForm/MetricsPanel/MetricConversionWindow'
import { MetricEventDetails } from 'scenes/experiments/ExperimentForm/MetricsPanel/MetricEventDetails'
import { MetricGoal } from 'scenes/experiments/ExperimentForm/MetricsPanel/MetricGoal'
import { MetricOutlierHandling } from 'scenes/experiments/ExperimentForm/MetricsPanel/MetricOutlierHandling'
import { MetricStepOrder } from 'scenes/experiments/ExperimentForm/MetricsPanel/MetricStepOrder'
import { MetricTypeTag } from 'scenes/experiments/MetricsView/shared/MetricTypeTag'
import { urls } from 'scenes/urls'

import type { ExperimentMetric } from '~/queries/schema/schema-general'

import { getDefaultMetricTitle } from 'products/experiments/frontend/components/MetricsView/shared/utils'
import { MetricContext } from 'products/experiments/frontend/modals/ExperimentMetricModal/experimentMetricModalLogic'

import { sharedMetricDetailsModalLogic } from './sharedMetricDetailsModalLogic'

function MetricSummary({ metric }: { metric: ExperimentMetric }): JSX.Element | null {
    if (!metric.sharedMetricId) {
        return null
    }

    return (
        <div className="border rounded bg-surface-primary p-4">
            <div className="space-y-3">
                <div className="flex-1 min-w-0 gap-2">
                    <div className="flex items-center gap-2 mb-1">
                        <span className="font-semibold text-sm break-words">
                            {metric.name || getDefaultMetricTitle(metric)}
                        </span>
                        <Link
                            target="_blank"
                            className="font-semibold flex items-center"
                            to={urls.experimentsSharedMetric(metric.sharedMetricId)}
                        >
                            <IconOpenInNew fontSize="18" />
                        </Link>
                    </div>
                    <MetricEventDetails metric={metric} />
                    <div className="flex items-center mt-2 gap-1">
                        <MetricTypeTag metric={metric} />
                        <LemonTag type="option" size="small">
                            Shared metric
                        </LemonTag>
                    </div>
                </div>

                <div className="border-t border-border" />

                <div className="space-y-1">
                    <MetricGoal metric={metric} />
                    <MetricConversionWindow metric={metric} />
                    <MetricStepOrder metric={metric} />
                    <MetricOutlierHandling metric={metric} />
                </div>
            </div>
        </div>
    )
}

export function SharedMetricDetailsModal({
    onDelete,
}: {
    onDelete: (sharedMetricId: number, context: MetricContext) => void
}): JSX.Element | null {
    const { isModalOpen, sharedMetric, context } = useValues(sharedMetricDetailsModalLogic)
    const { closeSharedMetricDetailModal } = useActions(sharedMetricDetailsModalLogic)

    if (!sharedMetric || !sharedMetric.sharedMetricId) {
        return null
    }

    return (
        <LemonModal
            isOpen={isModalOpen}
            onClose={closeSharedMetricDetailModal}
            maxWidth={800}
            title="Shared metric"
            footer={
                <div className="flex justify-between w-full">
                    <div>
                        {sharedMetric && (
                            <LemonButton
                                status="danger"
                                onClick={() => {
                                    if (!sharedMetric.sharedMetricId) {
                                        return
                                    }
                                    onDelete(sharedMetric.sharedMetricId, context)
                                    closeSharedMetricDetailModal()
                                }}
                                type="secondary"
                            >
                                Remove from experiment
                            </LemonButton>
                        )}
                    </div>
                    <div className="flex gap-2">
                        <LemonButton onClick={closeSharedMetricDetailModal} type="secondary">
                            Close
                        </LemonButton>
                    </div>
                </div>
            }
        >
            {sharedMetric && <MetricSummary metric={sharedMetric} />}
        </LemonModal>
    )
}
