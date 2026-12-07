import { useValues } from 'kea'

import { IconClock } from '@posthog/icons'
import { Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'

import { aiVisibilityDataFreshnessLogic } from './aiVisibilityDataFreshnessLogic'
import { AiVisibilityTag } from './AiVisibilityTag'
import { engineLabel } from './utils'

/** When the latest run finished, and each engine's schedule in a tooltip, at the end of a filter bar. Shows nothing
 *  until each value has loaded, since the page reads fine without them. */
export const ContentAutopilotDataFreshness = (): JSX.Element | null => {
    const { lastRun, cadence } = useValues(aiVisibilityDataFreshnessLogic)
    const endedAt = lastRun?.ended_at ?? null

    const schedules = cadence?.engines ?? []
    if (!endedAt && schedules.length === 0) {
        return null
    }

    return (
        <div className="ml-auto flex items-center gap-2" data-attr="content-autopilot-data-freshness">
            {endedAt ? (
                <AiVisibilityTag type="muted" data-attr="content-autopilot-last-updated">
                    <span className="text-muted">Updated</span>
                    <TZLabel time={endedAt} />
                </AiVisibilityTag>
            ) : null}
            {schedules.length > 0 ? (
                <Tooltip>
                    <TooltipTrigger
                        render={<span tabIndex={0} className="inline-flex" aria-label="Engine schedules" />}
                    >
                        <AiVisibilityTag type="muted" data-attr="content-autopilot-engine-cadence">
                            <IconClock />
                        </AiVisibilityTag>
                    </TooltipTrigger>
                    <TooltipContent>
                        <ul className="m-0 flex flex-col gap-0.5 p-0">
                            {schedules.map(({ engine, label }) => (
                                <li key={engine} className="flex justify-between gap-4">
                                    <span>{engineLabel(engine)}</span>
                                    <span>{label}</span>
                                </li>
                            ))}
                        </ul>
                    </TooltipContent>
                </Tooltip>
            ) : null}
        </div>
    )
}
