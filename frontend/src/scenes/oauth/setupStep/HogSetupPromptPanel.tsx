import { useActions, useValues } from 'kea'

import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { oauthConnectSetupStepLogic } from './oauthConnectSetupStepLogic'

export function HogSetupPromptPanel(): JSX.Element {
    const { appName, hogSetupPrompt } = useValues(oauthConnectSetupStepLogic)
    const { promptCopied } = useActions(oauthConnectSetupStepLogic)

    return (
        <div className="flex flex-col gap-3" data-attr="oauth-setup-step-panel-hog_setup">
            <div className="flex flex-col gap-1">
                <h3 className="text-base font-semibold m-0">Set up with your coding agent</h3>
                <p className="text-sm text-secondary m-0">
                    Paste this prompt into your coding agent, in your project's folder. The agent runs the PostHog
                    command line tool, which adds PostHog to your code and checks that events arrive.
                </p>
            </div>
            <CodeSnippet language={Language.Text} wrap thing="prompt" onCopy={promptCopied}>
                {hogSetupPrompt}
            </CodeSnippet>
            <p className="text-xs text-secondary m-0">
                {`Copy it now, then continue to ${appName}. You can paste it into your coding agent at any time.`}
            </p>
        </div>
    )
}
