import { useValues } from 'kea'

import { Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'

import { aiVisibilityDataFreshnessLogic } from './aiVisibilityDataFreshnessLogic'
import { AiVisibilityTag } from './AiVisibilityTag'
import { engineLabel } from './utils'

/** When the latest run finished and how often the engines run, at the end of a filter bar. Shows nothing
 *  until each value has loaded, since the page reads fine without them. */
export const ContentAutopilotDataFreshness = (): JSX.Element | null => {
    const { lastRun, cadence } = useValues(aiVisibilityDataFreshnessLogic)
    const endedAt = lastRun?.ended_at ?? null

    if (!endedAt && !cadence?.summary) {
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
            {cadence?.summary ? (
                <Tooltip>
                    <TooltipTrigger render={<span className="inline-flex" />}>
                        <AiVisibilityTag type="muted" data-attr="content-autopilot-engine-cadence">
                            <span className="text-muted">Runs</span>
                            {cadence.summary}
                        </AiVisibilityTag>
                    </TooltipTrigger>
                    <TooltipContent>
                        <ul className="m-0 flex flex-col gap-0.5 p-0">
                            {cadence.engines.map(({ engine, label }) => (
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
