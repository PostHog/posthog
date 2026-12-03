import { useValues } from 'kea'

import { dayjs } from 'lib/dayjs'

import { abTestExperimentLogic } from '../../steps/abTestExperimentLogic'
import { abTestState, shippedVariant, variantLabel } from '../../steps/abTestSummary'
import { TileBadge } from './TileBadge'

/** A published test's tile shows where the test stands, in place of its path count. */
export function ABTestTileBadge({
    experimentId,
    holdout,
    color,
    fallback,
}: {
    experimentId: number
    holdout: boolean
    color: string
    fallback?: string
}): JSX.Element | null {
    const { experiment } = useValues(abTestExperimentLogic({ experimentId }))
    const state = experiment ? abTestState(experiment) : null
    const shipped = experiment && shippedVariant(experiment)
    let text = fallback
    if (state === 'winner' && shipped) {
        text = `${variantLabel(shipped, holdout)} won`
    } else if (state === 'stopped') {
        text = 'Test stopped'
    } else if (experiment && state === 'testing') {
        // The tile doesn't load the results, so it can't tell which floor the test is heading for.
        text = `Testing, day ${dayjs().diff(dayjs(experiment.start_date), 'day')}`
    }
    return text ? (
        <TileBadge placement="setting" color={color}>
            {text}
        </TileBadge>
    ) : null
}
