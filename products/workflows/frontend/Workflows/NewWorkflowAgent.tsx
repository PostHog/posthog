import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { AiFirstCreateScene } from 'scenes/max/aiFirstCreate/AiFirstCreateScene'
import { aiFirstHandoffLogic } from 'scenes/max/aiFirstCreate/aiFirstHandoffLogic'

import { iconForType } from '~/layout/panel-layout/ProjectTree/defaultTree'

import { NEW_WORKFLOW_HANDOFF } from './newWorkflowHandoff'
import { newWorkflowLogic } from './newWorkflowLogic'
import { NewWorkflowModal } from './NewWorkflowModal'
import { NEW_WORKFLOW_SUGGESTIONS } from './workflowAgentContext'

/** The AI-first "New workflow" screen: the composer first, with the template modal behind the escape hatch. */
export function NewWorkflowAgent(): JSX.Element {
    const { openEditorFromAiComposer, aiPromptConsumed } = useActions(newWorkflowLogic)
    const { pendingAiPrompt } = useValues(newWorkflowLogic)
    const { fillComposer } = useActions(aiFirstHandoffLogic(NEW_WORKFLOW_HANDOFF))

    // Runs after the scene's own mount effect, which empties the shared composer.
    useEffect(() => {
        if (pendingAiPrompt) {
            fillComposer(pendingAiPrompt)
            aiPromptConsumed()
        }
    }, [pendingAiPrompt, fillComposer, aiPromptConsumed])

    return (
        <>
            <AiFirstCreateScene
                handoff={NEW_WORKFLOW_HANDOFF}
                banner="We're trialling building workflows with PostHog AI. Describe what you want and it drafts the workflow for you to refine."
                escapeHatchLabel="Use the editor instead"
                onEscapeHatch={openEditorFromAiComposer}
                suggestions={NEW_WORKFLOW_SUGGESTIONS}
                suggestionIcon={iconForType('workflows')}
                dataAttr="new-workflow-agent"
            />
            <NewWorkflowModal />
        </>
    )
}
