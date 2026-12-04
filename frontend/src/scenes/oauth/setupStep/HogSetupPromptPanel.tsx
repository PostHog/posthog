import { useActions, useValues } from 'kea'

import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { oauthConnectSetupStepLogic } from './oauthConnectSetupStepLogic'

export function HogSetupPromptPanel(): JSX.Element {
    const { appName, hogSetupPrompt } = useValues(oauthConnectSetupStepLogic)
    const { promptCopied } = useActions(oauthConnectSetupStepLogic)

    return (
        <>
            <CodeSnippet language={Language.Text} wrap thing="prompt" onCopy={promptCopied}>
                {hogSetupPrompt}
            </CodeSnippet>
            <p className="text-xs text-secondary m-0">
                {`Copy it now, then continue to ${appName}. You can paste it into your coding agent at any time.`}
            </p>
        </>
    )
}
