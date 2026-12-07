import { useValues } from 'kea'

import { LemonTag } from '@posthog/lemon-ui'

import { abTestExperimentLogic } from './hogflows/steps/abTestExperimentLogic'
import { abTestState } from './hogflows/steps/abTestSummary'

/** Shows a running test, or a shipped winner, on a row of the workflows list. */
export function WorkflowABTestTag({ experimentId }: { experimentId: number }): JSX.Element | null {
    const { experiment } = useValues(abTestExperimentLogic({ experimentId }))
    const state = experiment ? abTestState(experiment) : null
    if (state !== 'testing' && state !== 'winner') {
        return null
    }
    return (
        <LemonTag type={state === 'winner' ? 'success' : 'highlight'} data-attr="workflow-list-ab-test">
            {state === 'winner' ? 'Winner found' : 'Testing'}
        </LemonTag>
    )
}
