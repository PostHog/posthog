import { useActions, useValues } from 'kea'

import { LemonSelect } from '@posthog/lemon-ui'

import type { AutoresearchPipelineApi } from '../generated/api.schemas'
import { RESEARCH_MODE, researchModeOptions, researchModeSetBy, researchScheduleLine } from '../researchMode'
import { researchModeLogic } from '../researchModeLogic'
import { ResearchModeTag } from '../ResearchModeTag'
import { SectionCard } from './SectionCard'

/** What the model's next scheduled research run is, who decided it and why, and the control to change it. */
export function ResearchModeCard({ pipeline }: { pipeline: AutoresearchPipelineApi }): JSX.Element {
    const { savingResearchMode, researchModeDisabledReason } = useValues(researchModeLogic({ id: pipeline.id }))
    const { setResearchMode } = useActions(researchModeLogic({ id: pipeline.id }))
    const setBy = researchModeSetBy(pipeline)
    return (
        <SectionCard
            title={
                <>
                    Research mode
                    <ResearchModeTag pipeline={pipeline} />
                </>
            }
            actions={
                <LemonSelect
                    size="small"
                    value={pipeline.research_mode}
                    options={researchModeOptions(pipeline.iterations_per_run ?? 1).map((option) => ({
                        value: option.value,
                        label: option.label,
                        disabledReason: option.disabledReason,
                        labelInMenu: (
                            <div className="flex flex-col py-1 max-w-80">
                                <span className="font-semibold">{option.label}</span>
                                <span className="text-xs text-secondary whitespace-normal">{option.description}</span>
                            </div>
                        ),
                    }))}
                    onChange={(mode) => setResearchMode(mode, 'research_card')}
                    loading={savingResearchMode}
                    disabledReason={researchModeDisabledReason}
                    dropdownMatchSelectWidth={false}
                    data-attr="autoresearch-research-mode-select"
                />
            }
        >
            <div className="space-y-1 text-sm">
                <p className="mb-0">{RESEARCH_MODE[pipeline.research_mode].description}</p>
                <p className="mb-0 text-secondary">{researchScheduleLine(pipeline)}</p>
                {pipeline.research_mode_reason && (
                    <p className="mb-0 text-secondary whitespace-pre-line">Reason: {pipeline.research_mode_reason}</p>
                )}
                {setBy && <p className="mb-0 text-xs text-muted">{setBy}</p>}
            </div>
        </SectionCard>
    )
}
