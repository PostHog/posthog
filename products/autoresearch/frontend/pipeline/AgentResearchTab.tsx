import { useValues } from 'kea'

import { autoresearchPipelineLogic } from '../autoresearchPipelineLogic'
import { ExperimentDrawer } from './ExperimentDrawer'
import { ResearchModeCard } from './ResearchModeCard'
import { StatusBrief } from './StatusBrief'
import { SteerAgentBar } from './SteerAgentBar'
import { TrainingTab } from './TrainingTab'

/** Where the live model stands, what the next research run is, how to steer it, then what the agent did (search chart, run log). */
export function AgentResearchTab(): JSX.Element {
    const { pipeline } = useValues(autoresearchPipelineLogic)
    return (
        <div className="@container space-y-4 min-w-0">
            <StatusBrief />
            {pipeline && pipeline.status !== 'draft' && <ResearchModeCard pipeline={pipeline} />}
            <SteerAgentBar />
            <TrainingTab />
            <ExperimentDrawer />
        </div>
    )
}
