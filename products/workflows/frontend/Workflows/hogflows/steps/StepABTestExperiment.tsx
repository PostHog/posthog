import { useValues } from 'kea'

import { LemonSkeleton, Link } from '@posthog/lemon-ui'

import { LemonField } from 'lib/lemon-ui/LemonField'
import { urls } from 'scenes/urls'

import { abTestExperimentLogic } from './abTestExperimentLogic'
import { experimentSplit } from './abTestSplitsLogic'

const VARIANTS = ['control', 'test']

/** A published test's split, metric and goal live in its experiment, so the panel only shows them. */
export function StepABTestExperiment({
    experimentId,
    holdout,
}: {
    experimentId: number
    holdout?: boolean
}): JSX.Element {
    const { experiment, experimentLoading } = useValues(abTestExperimentLogic({ experimentId }))

    if (experimentLoading && !experiment) {
        return <LemonSkeleton className="h-24 w-full" />
    }
    if (!experiment) {
        return (
            <div className="text-sm text-secondary">
                Couldn't load this test's experiment.{' '}
                <Link to={urls.experiment(experimentId)} target="_blank">
                    Open it
                </Link>{' '}
                to see the test.
            </div>
        )
    }

    const split = experimentSplit(experiment)
    const metric = experiment.metrics?.[0]
    const metricWindow = metric?.conversion_window
    const metricText = `${metric?.name || 'Primary metric'}${metricWindow ? `, within ${metricWindow} ${metric?.conversion_window_unit}${metricWindow === 1 ? '' : 's'}` : ''}`

    return (
        <div className="flex flex-col gap-4" data-attr="workflow-ab-test-experiment">
            <div className="text-sm text-secondary">
                This test runs as the experiment{' '}
                <Link to={urls.experiment(experimentId)} target="_blank">
                    {experiment.name}
                </Link>
                . Change it there.
            </div>
            <LemonField.Pure label="Split">
                <div className="flex flex-col gap-1 text-sm">
                    {VARIANTS.map((variant, index) => (
                        <span
                            key={variant}
                        >{`${index === 0 ? 'Control' : holdout ? 'Holdout' : 'Challenger'}: ${split[variant] ?? 0}%`}</span>
                    ))}
                </div>
            </LemonField.Pure>
            <LemonField.Pure label="Winning metric">
                <span className="text-sm">{metricText}</span>
            </LemonField.Pure>
        </div>
    )
}
