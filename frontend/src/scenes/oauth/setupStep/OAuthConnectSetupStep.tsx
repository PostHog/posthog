import { useActions, useMountedLogic, useValues } from 'kea'

import { IconChevronRight, IconGithub, IconGlobe, IconTerminal } from '@posthog/icons'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { AuthCardTitle } from 'scenes/authentication/shared/authScene/AuthCardTitle'

import { GitHubPullRequestPanel } from './GitHubPullRequestPanel'
import { HogSetupPromptPanel } from './HogSetupPromptPanel'
import { NoCodebasePanel } from './NoCodebasePanel'
import { type OAuthSetupStepOption, oauthConnectSetupStepLogic } from './oauthConnectSetupStepLogic'
import { setupStepGitHubLogic } from './setupStepGitHubLogic'

type SetupOption = {
    key: OAuthSetupStepOption
    icon: JSX.Element
    title: string
    description: string
    heading: string
    intro: string
    Panel: () => JSX.Element
}

const SETUP_OPTIONS: SetupOption[] = [
    {
        key: 'hog_setup',
        icon: <IconTerminal />,
        title: 'Set up with your coding agent',
        description: 'Copy a prompt to paste into the coding agent you use in your project.',
        heading: 'Set up with your coding agent',
        intro: "Paste this prompt into your coding agent, in your app's folder. The agent runs the PostHog command line tool, which adds PostHog to your code and checks that events arrive.",
        Panel: HogSetupPromptPanel,
    },
    {
        key: 'github',
        icon: <IconGithub />,
        title: 'Open a pull request',
        description: 'Connect GitHub and pick a repository. The setup agent opens a pull request that adds PostHog.',
        heading: 'Open a pull request',
        intro: 'The setup agent runs in the cloud and opens a pull request that adds PostHog to your code. Review and merge it when you are ready.',
        Panel: GitHubPullRequestPanel,
    },
    {
        key: 'no_codebase',
        icon: <IconGlobe />,
        title: "I don't have a codebase",
        description: 'Add PostHog to a site built with Webflow, WordPress, Framer, or another website builder.',
        heading: 'Add PostHog to your website builder',
        intro: 'PostHog has guides for Webflow, WordPress, Framer, Shopify, Bubble, and other website builders. Follow the guide for yours to add PostHog to your site.',
        Panel: NoCodebasePanel,
    },
]

export function OAuthConnectSetupStep(): JSX.Element {
    const { appName, selectedOption, pullRequestOptionAvailable, isOauthAuthorizationSubmitting } =
        useValues(oauthConnectSetupStepLogic)
    const { selectOption, showAllOptions, continueToClient, skip } = useActions(oauthConnectSetupStepLogic)
    // Back unmounts the GitHub panel, and the run it started has to outlive it.
    useMountedLogic(setupStepGitHubLogic)

    const options = SETUP_OPTIONS.filter((option) => option.key !== 'github' || pullRequestOptionAvailable)
    const selected = SETUP_OPTIONS.find((option) => option.key === selectedOption)
    const processingReason = isOauthAuthorizationSubmitting ? 'Processing...' : undefined

    return (
        <>
            <div className="shrink-0 mb-3">
                <AuthCardTitle
                    title="Add PostHog to your app"
                    sub={`${appName} can answer questions about your app once PostHog receives its events. Choose a way to set it up, or skip for now. ${appName} finishes connecting when you continue.`}
                    className="mb-2"
                />
            </div>
            <div className="AuthScene__card flex flex-col min-h-0 overflow-hidden" data-attr="oauth-setup-step">
                <div className="flex flex-col gap-4 p-4 sm:p-6 min-h-0 overflow-y-auto">
                    {selected ? (
                        <div className="flex flex-col gap-3" data-attr={`oauth-setup-step-panel-${selected.key}`}>
                            <div className="flex flex-col gap-1">
                                <h3 className="text-base font-semibold m-0">{selected.heading}</h3>
                                <p className="text-sm text-secondary m-0">{selected.intro}</p>
                            </div>
                            <selected.Panel />
                        </div>
                    ) : (
                        <div className="flex flex-col gap-1">
                            {options.map((option) => (
                                <LemonButton
                                    key={option.key}
                                    fullWidth
                                    icon={option.icon}
                                    sideIcon={<IconChevronRight className="size-3" />}
                                    onClick={() => selectOption(option.key)}
                                    disabledReason={processingReason}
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
                    {selected ? (
                        <>
                            <LemonButton
                                type="tertiary"
                                status="alt"
                                onClick={showAllOptions}
                                disabledReason={processingReason}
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
