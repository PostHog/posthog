import { useValues } from 'kea'

import { ContentAutopilotKeywordsActions } from './ContentAutopilotKeywordsActions'
import { contentAutopilotLogic } from './contentAutopilotLogic'
import { ContentAutopilotMethodPopover } from './ContentAutopilotMethodPopover'
import { contentAutopilotPromptDetailLogic } from './contentAutopilotPromptDetailLogic'
import { ContentAutopilotPromptsActions } from './ContentAutopilotPromptsActions'

/** The open AI visibility tab's actions, for the scene header. */
export const ContentAutopilotSceneActions = (): JSX.Element => {
    const { workspaceTab } = useValues(contentAutopilotLogic)
    const { promptId } = useValues(contentAutopilotPromptDetailLogic)

    const actions = promptId ? null : workspaceTab === 'prompts' ? (
        <ContentAutopilotPromptsActions />
    ) : workspaceTab === 'keywords' ? (
        <ContentAutopilotKeywordsActions />
    ) : null

    // The scene header sits outside the AI visibility root, so it scopes quill's tokens itself.
    return (
        <div className="contents" data-quill>
            <ContentAutopilotMethodPopover />
            {actions}
        </div>
    )
}
