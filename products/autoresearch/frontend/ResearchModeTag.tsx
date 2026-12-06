import { LemonTag, Tooltip } from '@posthog/lemon-ui'

import type { AutoresearchPipelineApi } from './generated/api.schemas'
import { RESEARCH_MODE } from './researchMode'

/** The model's research mode as a tag, with what it means and why it was set in the tooltip. */
export function ResearchModeTag({
    pipeline,
}: {
    pipeline: Pick<AutoresearchPipelineApi, 'research_mode' | 'research_mode_reason'>
}): JSX.Element {
    const mode = RESEARCH_MODE[pipeline.research_mode]
    return (
        <Tooltip
            title={
                <div className="space-y-1">
                    <div>{mode.description}</div>
                    {pipeline.research_mode_reason && <div>Reason: {pipeline.research_mode_reason}</div>}
                </div>
            }
        >
            <LemonTag type={mode.tagType} data-attr="autoresearch-research-mode-tag">
                {mode.label}
            </LemonTag>
        </Tooltip>
    )
}
