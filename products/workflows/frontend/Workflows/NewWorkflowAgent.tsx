import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { AiFirstCreateScene } from 'scenes/max/aiFirstCreate/AiFirstCreateScene'

import { iconForType } from '~/layout/panel-layout/ProjectTree/defaultTree'

import { NEW_WORKFLOW_HANDOFF, NEW_WORKFLOW_PROMPT_PARAM } from './newWorkflowHandoff'
import { newWorkflowLogic } from './newWorkflowLogic'
import { NewWorkflowModal } from './NewWorkflowModal'
import { NEW_WORKFLOW_SUGGESTIONS } from './workflowAgentContext'

/** The AI-first "New workflow" screen: the composer first, with the template modal behind the escape hatch. */
export function NewWorkflowAgent(): JSX.Element {
    const { openEditorFromAiComposer } = useActions(newWorkflowLogic)
    const { searchParams } = useValues(router)
    const initialPrompt = searchParams[NEW_WORKFLOW_PROMPT_PARAM]

    return (
        <>
            <AiFirstCreateScene
                handoff={NEW_WORKFLOW_HANDOFF}
                banner="We're trialling building workflows with PostHog AI. Describe what you want and it drafts the workflow for you to refine."
                escapeHatchLabel="Use the editor instead"
                onEscapeHatch={openEditorFromAiComposer}
                suggestions={NEW_WORKFLOW_SUGGESTIONS}
                suggestionIcon={iconForType('workflows')}
                initialPrompt={typeof initialPrompt === 'string' ? initialPrompt : undefined}
                dataAttr="new-workflow-agent"
            />
            <NewWorkflowModal />
        </>
    )
}
