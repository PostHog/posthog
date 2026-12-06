import { MakeLogicType, actions, connect, kea, key, listeners, path, props, reducers, selectors } from 'kea'
import posthog from 'posthog-js'

import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { teamLogic } from 'scenes/teamLogic'

import { AutoresearchPipelineLogicProps, autoresearchPipelineLogic } from './autoresearchPipelineLogic'
import { autoresearchPartialUpdate } from './generated/api'
import type { AutoresearchPipelineApi } from './generated/api.schemas'
import { RESEARCH_MODE, ResearchMode } from './researchMode'

export type ResearchModeChangeSource = 'research_card' | 'attention_banner'

export interface researchModeLogicValues {
    currentTeamId: number | null
    pipeline: AutoresearchPipelineApi | null
    savingResearchMode: boolean
    researchModeDisabledReason: string | undefined
}

export interface researchModeLogicActions {
    loadPipelineSuccess: (pipeline: AutoresearchPipelineApi | null) => {
        pipeline: AutoresearchPipelineApi | null
        payload?: any
    }
    setResearchMode: (
        mode: ResearchMode,
        source: ResearchModeChangeSource
    ) => { mode: ResearchMode; source: ResearchModeChangeSource }
    setResearchModeFinished: () => { value: true }
}

export type researchModeLogicType = MakeLogicType<
    researchModeLogicValues,
    researchModeLogicActions,
    AutoresearchPipelineLogicProps
>

export const researchModeLogic = kea<researchModeLogicType>([
    props({} as AutoresearchPipelineLogicProps),
    key((props) => props.id),
    path((key) => ['products', 'autoresearch', 'frontend', 'researchModeLogic', key]),
    connect((props: AutoresearchPipelineLogicProps) => ({
        values: [teamLogic, ['currentTeamId'], autoresearchPipelineLogic(props), ['pipeline']],
        actions: [autoresearchPipelineLogic(props), ['loadPipelineSuccess']],
    })),
    actions({
        setResearchMode: (mode: ResearchMode, source: ResearchModeChangeSource) => ({ mode, source }),
        setResearchModeFinished: true,
    }),
    reducers({
        savingResearchMode: [
            false,
            {
                setResearchMode: () => true,
                setResearchModeFinished: () => false,
            },
        ],
    }),
    selectors({
        researchModeDisabledReason: [
            (s) => [s.pipeline, s.savingResearchMode],
            (pipeline: AutoresearchPipelineApi | null, savingResearchMode: boolean): string | undefined => {
                if (savingResearchMode) {
                    return 'The research mode is saving'
                }
                if (!pipeline) {
                    return 'The model is loading'
                }
                if (pipeline.status === 'archived') {
                    return 'This model is archived'
                }
                return undefined
            },
        ],
    }),
    listeners(({ actions, values, props }) => ({
        setResearchMode: async ({ mode, source }) => {
            const { pipeline, currentTeamId } = values
            if (!pipeline || !currentTeamId || pipeline.research_mode === mode) {
                actions.setResearchModeFinished()
                return
            }
            const previousMode = pipeline.research_mode
            try {
                actions.loadPipelineSuccess(
                    await autoresearchPartialUpdate(String(currentTeamId), props.id, { research_mode: mode })
                )
                // pinned: analytics event name. Renaming breaks insights built on it.
                posthog.capture('autoresearch research mode changed', {
                    pipeline_id: props.id,
                    research_mode: mode,
                    previous_research_mode: previousMode,
                    source,
                })
                lemonToast.success(`Research mode set to ${RESEARCH_MODE[mode].label.toLowerCase()}.`)
            } catch {
                posthog.capture('autoresearch model action failed', {
                    action: 'research_mode',
                    pipeline_id: props.id,
                    research_mode: mode,
                })
                lemonToast.error("Couldn't change the research mode. Try again.")
            } finally {
                actions.setResearchModeFinished()
            }
        },
    })),
])
