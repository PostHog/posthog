import { useValues } from 'kea'

import { ExperimentImplementationDetails } from 'products/experiments/frontend/components/ExperimentImplementationDetails'
import { WebExperimentImplementationDetails } from 'products/experiments/frontend/components/WebExperimentImplementationDetails'
import { experimentLogic } from 'products/experiments/frontend/experimentLogic'

export function ExperimentHeader(): JSX.Element {
    const { experiment, isExperimentLaunched } = useValues(experimentLogic)

    return (
        <>
            {!isExperimentLaunched && (
                <div className="border rounded bg-surface-primary p-4">
                    {experiment.type === 'web' ? (
                        <WebExperimentImplementationDetails experiment={experiment} />
                    ) : (
                        <ExperimentImplementationDetails experiment={experiment} placement="draft_header" />
                    )}
                </div>
            )}
        </>
    )
}
