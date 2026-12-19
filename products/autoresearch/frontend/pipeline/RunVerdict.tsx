import { LemonTag, Tooltip } from '@posthog/lemon-ui'

import type { AutoresearchTrainingRunApi } from '../generated/api.schemas'
import { runVerdict } from '../researchMode'

/** The agent's advice at the end of a run, its reason, and whether PostHog acted on it. */
export function RunVerdict({ run }: { run: AutoresearchTrainingRunApi }): JSX.Element | null {
    const verdict = runVerdict(run)
    if (!verdict) {
        return null
    }
    return (
        <div className="flex flex-wrap items-baseline gap-x-1 gap-y-1 text-xs text-secondary">
            <span>Agent advice:</span>
            <LemonTag size="small" type="default">
                {verdict.label}
            </LemonTag>
            {verdict.applied !== null && (
                <Tooltip title={verdict.appliedExplanation}>
                    <span className="cursor-help">· {verdict.applied ? 'Applied' : 'Not applied'}</span>
                </Tooltip>
            )}
            {verdict.reason && <span className="basis-full">{verdict.reason}</span>}
        </div>
    )
}
