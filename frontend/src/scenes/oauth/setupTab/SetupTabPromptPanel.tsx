import { useActions, useValues } from 'kea'

import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { oauthSetupTabLogic } from './oauthSetupTabLogic'

export function SetupTabPromptPanel(): JSX.Element {
    const { hogSetupPrompt } = useValues(oauthSetupTabLogic)
    const { promptCopied } = useActions(oauthSetupTabLogic)

    return (
        <CodeSnippet language={Language.Text} wrap thing="prompt" onCopy={promptCopied}>
            {hogSetupPrompt}
        </CodeSnippet>
    )
}
