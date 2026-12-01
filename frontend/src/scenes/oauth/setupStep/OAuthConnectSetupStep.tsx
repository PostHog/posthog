import { useActions, useValues } from 'kea'

import { IconChevronRight, IconGithub, IconGlobe, IconTerminal } from '@posthog/icons'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { AuthCardTitle } from 'scenes/authentication/shared/authScene/AuthCardTitle'

import { GitHubPullRequestPanel } from './GitHubPullRequestPanel'
import { HogSetupPromptPanel } from './HogSetupPromptPanel'
import { NoCodebasePanel } from './NoCodebasePanel'
import { type OAuthSetupStepOption, oauthConnectSetupStepLogic } from './oauthConnectSetupStepLogic'

type SetupOption = {
    key: OAuthSetupStepOption
    icon: JSX.Element
    title: string
    description: string
}

const CODING_AGENT_OPTION: SetupOption = {
    key: 'hog_setup',
    icon: <IconTerminal />,
    title: 'Set up with your coding agent',
    description: 'Copy a prompt to paste into the coding agent you use in your project.',
}

const PULL_REQUEST_OPTION: SetupOption = {
    key: 'github',
    icon: <IconGithub />,
    title: 'Open a pull request',
    description: 'Connect GitHub and pick a repository. The setup agent opens a pull request that adds PostHog.',
}

const NO_CODEBASE_OPTION: SetupOption = {
    key: 'no_codebase',
    icon: <IconGlobe />,
    title: "I don't have a codebase",
    description: 'Add PostHog to a site built with Webflow, WordPress, Framer, or another website builder.',
}

const PANELS: Record<OAuthSetupStepOption, () => JSX.Element> = {
    hog_setup: HogSetupPromptPanel,
    github: GitHubPullRequestPanel,
    no_codebase: NoCodebasePanel,
}

export function OAuthConnectSetupStep(): JSX.Element {
    const { appName, selectedOption, pullRequestOptionAvailable, isOauthAuthorizationSubmitting } =
        useValues(oauthConnectSetupStepLogic)
    const { selectOption, showAllOptions, continueToClient, skip } = useActions(oauthConnectSetupStepLogic)

    const options = pullRequestOptionAvailable
        ? [CODING_AGENT_OPTION, PULL_REQUEST_OPTION, NO_CODEBASE_OPTION]
        : [CODING_AGENT_OPTION, NO_CODEBASE_OPTION]
    const Panel = selectedOption ? PANELS[selectedOption] : null

    return (
        <>
            <div className="shrink-0 mb-3">
                <AuthCardTitle
                    title="Add PostHog to your app"
                    sub={`${appName} can answer questions about your app once PostHog receives its events. Choose a way to set it up, or skip for now.`}
                    className="mb-2"
                />
            </div>
            <div className="AuthScene__card flex flex-col min-h-0 overflow-hidden" data-attr="oauth-setup-step">
                <div className="flex flex-col gap-4 p-4 sm:p-6 min-h-0 overflow-y-auto">
                    {Panel ? (
                        <Panel />
                    ) : (
                        <div className="flex flex-col gap-1">
                            {options.map((option) => (
                                <LemonButton
                                    key={option.key}
                                    fullWidth
                                    icon={option.icon}
                                    sideIcon={<IconChevronRight className="size-3" />}
                                    onClick={() => selectOption(option.key)}
                                    disabledReason={isOauthAuthorizationSubmitting ? 'Processing...' : undefined}
                                    data-attr={`oauth-setup-step-option-${option.key}`}
                                >
                                    <span className="flex min-w-0 flex-col py-0.5 text-left">
                                        <span className="font-semibold">{option.title}</span>
                                        <span className="whitespace-normal text-xs font-normal text-secondary">
                                            {option.description}
                                        </span>
                                    </span>
                                </LemonButton>
                            ))}
                        </div>
                    )}
                </div>
                <div className="shrink-0 flex flex-wrap justify-end gap-2 px-4 sm:px-6 py-4 border-t border-border">
                    {Panel ? (
                        <>
                            <LemonButton
                                type="tertiary"
                                status="alt"
                                onClick={showAllOptions}
                                disabledReason={isOauthAuthorizationSubmitting ? 'Processing...' : undefined}
                                data-attr="oauth-setup-step-back"
                            >
                                Back
                            </LemonButton>
                            <LemonButton
                                type="primary"
                                onClick={continueToClient}
                                loading={isOauthAuthorizationSubmitting}
                                data-attr="oauth-setup-step-continue"
                            >
                                {`Continue to ${appName}`}
                            </LemonButton>
                        </>
                    ) : (
                        <LemonButton
                            type="tertiary"
                            status="alt"
                            onClick={skip}
                            loading={isOauthAuthorizationSubmitting}
                            data-attr="oauth-setup-step-skip"
                        >
                            {`Skip, take me back to ${appName}`}
                        </LemonButton>
                    )}
                </div>
            </div>
        </>
    )
}
