import { useValues } from 'kea'

import { LemonSkeleton, Link } from '@posthog/lemon-ui'

import { LemonField } from 'lib/lemon-ui/LemonField'
import { urls } from 'scenes/urls'

import { abTestExperimentLogic } from './abTestExperimentLogic'

type FlagVariant = { key: string; rollout_percentage: number }

/** A published test's split, metric and goal live in its experiment, so the panel only shows them. */
export function StepABTestExperiment({ experimentId }: { experimentId: number }): JSX.Element {
    const { experiment, experimentLoading } = useValues(abTestExperimentLogic({ experimentId }))

    if (experimentLoading && !experiment) {
        return <LemonSkeleton className="h-24 w-full" />
    }
    if (!experiment) {
        return (
            <div className="text-sm text-secondary">
                Couldn't load this test's experiment. <Link to={urls.experiment(experimentId)}>Open it</Link> to see the
                test.
            </div>
        )
    }

    const multivariate = experiment.feature_flag?.filters?.multivariate as { variants?: FlagVariant[] } | undefined
    const variants = multivariate?.variants ?? []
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
                    {variants.map((variant, index) => (
                        <span
                            key={variant.key}
                        >{`${index === 0 ? 'Control' : 'Challenger'}: ${variant.rollout_percentage}%`}</span>
                    ))}
                </div>
            </LemonField.Pure>
            <LemonField.Pure label="Winning metric">
                <span className="text-sm">{metricText}</span>
            </LemonField.Pure>
        </div>
    )
}
