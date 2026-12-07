import { BindLogic, useActions, useValues } from 'kea'

import { IconChevronRight } from '@posthog/icons'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { Link } from 'lib/lemon-ui/Link'
import { AuthCardTitle } from 'scenes/authentication/shared/authScene/AuthCardTitle'

import { SETUP_OPTIONS, type SetupOptionKey } from '../setupOptions'
import { GitHubPullRequestPanel } from '../setupStep/GitHubPullRequestPanel'
import { setupStepGitHubLogic } from '../setupStep/setupStepGitHubLogic'
import { type OAuthSetupTabLogicProps, oauthSetupTabLogic } from './oauthSetupTabLogic'
import { SetupTabDocsPanel } from './SetupTabDocsPanel'
import { SetupTabPromptPanel } from './SetupTabPromptPanel'

const SETUP_OPTION_PANELS: Record<SetupOptionKey, () => JSX.Element> = {
    hog_setup: SetupTabPromptPanel,
    github: GitHubPullRequestPanel,
    no_codebase: SetupTabDocsPanel,
}

const TAB_OPTIONS = SETUP_OPTIONS.map((option) => ({ ...option, Panel: SETUP_OPTION_PANELS[option.key] }))

export type OAuthSetupTabProps = OAuthSetupTabLogicProps & {
    redirectUrl?: string
}

export function OAuthSetupTab({ redirectUrl, ...logicProps }: OAuthSetupTabProps): JSX.Element {
    const logic = oauthSetupTabLogic(logicProps)
    const { placement, appName, setupProject, eventProperties, selectedOption, pullRequestOptionAvailable } =
        useValues(logic)
    const { selectOption, showAllOptions, finish } = useActions(logic)

    const options = TAB_OPTIONS.filter((option) => option.key !== 'github' || pullRequestOptionAvailable)
    const selected = TAB_OPTIONS.find((option) => option.key === selectedOption)
    const appIntro = `${appName} can answer questions about your app once PostHog receives its events. Choose a way to set it up.`

    return (
        <BindLogic logic={oauthSetupTabLogic} props={logicProps}>
            {/* Back unmounts the GitHub panel, and the run it started has to outlive it. */}
            <BindLogic
                logic={setupStepGitHubLogic}
                props={{ surface: 'oauth_setup_tab', setupProject, oauthClientEventProperties: eventProperties }}
            >
                <div className="shrink-0 mb-3">
                    <AuthCardTitle
                        title="Add PostHog to your app"
                        sub={
                            !appName ? (
                                'Choose a way to set it up.'
                            ) : placement === 'new_tab' ? (
                                `${appName} is connected, and you can go back to it at any time. ${appIntro}`
                            ) : (
                                <>
                                    <span>{`${appIntro} If ${appName} didn't open,`}</span>{' '}
                                    <Link to={redirectUrl} data-attr="oauth-setup-tab-reopen-app">
                                        open it again
                                    </Link>
                                    <span>.</span>
                                </>
                            )
                        }
                        className="mb-2"
                    />
                </div>
                <div className="AuthScene__card flex flex-col min-h-0 overflow-hidden" data-attr="oauth-setup-tab">
                    <div className="flex flex-col gap-4 p-4 sm:p-6 min-h-0 overflow-y-auto">
                        {selected ? (
                            <div className="flex flex-col gap-3" data-attr={`oauth-setup-tab-panel-${selected.key}`}>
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
                                        data-attr={`oauth-setup-tab-option-${option.key}`}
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
                    {(selected || placement === 'new_tab') && (
                        <div className="shrink-0 flex flex-wrap justify-end gap-2 px-4 sm:px-6 py-4 border-t border-border">
                            {selected && (
                                <LemonButton
                                    type="tertiary"
                                    status="alt"
                                    onClick={showAllOptions}
                                    data-attr="oauth-setup-tab-back"
                                >
                                    Back
                                </LemonButton>
                            )}
                            {placement === 'new_tab' && (
                                <LemonButton type="secondary" onClick={finish} data-attr="oauth-setup-tab-done">
                                    Done
                                </LemonButton>
                            )}
                        </div>
                    )}
                </div>
            </BindLogic>
        </BindLogic>
    )
}
