import { useActions, useValues } from 'kea'

import { LemonBanner } from '@posthog/lemon-ui'

import type { AutoresearchPipelineApi } from '../generated/api.schemas'
import { researchModeLogic } from '../researchModeLogic'

/** The model page warning for a model in needs attention: its scores may not be reliable, and research has stopped. */
export function NeedsAttentionBanner({ pipeline }: { pipeline: AutoresearchPipelineApi }): JSX.Element | null {
    const { savingResearchMode, researchModeDisabledReason } = useValues(researchModeLogic({ id: pipeline.id }))
    const { setResearchMode } = useActions(researchModeLogic({ id: pipeline.id }))
    if (pipeline.research_mode !== 'needs_attention') {
        return null
    }
    return (
        <LemonBanner
            type="warning"
            action={{
                children: 'Search again',
                onClick: () => setResearchMode('search', 'attention_banner'),
                loading: savingResearchMode,
                disabledReason: researchModeDisabledReason,
                'data-attr': 'autoresearch-needs-attention-search-again',
            }}
        >
            <div className="font-semibold">This model needs attention</div>
            {pipeline.research_mode_reason && (
                <div className="whitespace-pre-line">{pipeline.research_mode_reason}</div>
            )}
            <div className="text-xs mt-1">
                It keeps scoring, but its scores may not be reliable. No scheduled research runs until you search again.
            </div>
        </LemonBanner>
    )
}
