import { BindLogic, useActions, useValues } from 'kea'

import * as deskWizardPng from '@posthog/brand/hoggies/png/desk-wizard'
import * as handClaspPng from '@posthog/brand/hoggies/png/hand-clasp'

import { pngHoggie } from 'lib/brand/hoggies'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { Link } from 'lib/lemon-ui/Link'
import { cn } from 'lib/utils/css-classes'

import { GitHubPullRequestPanel } from '../setupStep/GitHubPullRequestPanel'
import { setupStepGitHubLogic } from '../setupStep/setupStepGitHubLogic'
import { type OAuthSetupTabLogicProps, oauthSetupTabLogic } from './oauthSetupTabLogic'
import { SetupTabInstallOptions } from './SetupTabInstallOptions'

const HedgehogHandClasp = pngHoggie(handClaspPng)
const HedgehogDeskWizard = pngHoggie(deskWizardPng)

export type OAuthSetupTabProps = OAuthSetupTabLogicProps & {
    redirectUrl?: string
}

export function OAuthSetupTab({ redirectUrl, ...logicProps }: OAuthSetupTabProps): JSX.Element {
    const logic = oauthSetupTabLogic(logicProps)
    const { placement, appName, setupProject, eventProperties, pullRequestFlowOpen } = useValues(logic)
    const { closePullRequestFlow, finish } = useActions(logic)

    const Hedgehog = pullRequestFlowOpen ? HedgehogDeskWizard : HedgehogHandClasp
    const title = pullRequestFlowOpen
        ? 'Open a pull request'
        : appName
          ? `${appName} is connected`
          : 'Add PostHog to your app'
    const detail = pullRequestFlowOpen
        ? 'The setup agent opens it for you.'
        : appName
          ? 'Next, add PostHog to your app.'
          : null
    const showReopenApp = placement === 'same_tab' && !pullRequestFlowOpen && !!appName && !!redirectUrl
    const showDone = placement === 'new_tab'
    const showBottomRow = showReopenApp || pullRequestFlowOpen || showDone

    return (
        <BindLogic logic={oauthSetupTabLogic} props={logicProps}>
            {/* Back unmounts the GitHub panel, and the run it started has to outlive it. */}
            <BindLogic
                logic={setupStepGitHubLogic}
                props={{ surface: 'oauth_setup_tab', setupProject, oauthClientEventProperties: eventProperties }}
            >
                <div className="AuthScene__card flex flex-col min-h-0 overflow-hidden" data-attr="oauth-setup-tab">
                    <div
                        className={cn(
                            'flex flex-col items-center gap-4 px-4 pt-6 sm:px-6 min-h-0 overflow-y-auto',
                            showBottomRow ? 'pb-3' : 'pb-6'
                        )}
                    >
                        <div
                            aria-hidden
                            className="flex size-24 shrink-0 items-center justify-center rounded-full bg-fill-highlight-50"
                        >
                            <Hedgehog className="size-21" loading="eager" />
                        </div>
                        <div className="flex flex-col items-center gap-1 text-center">
                            <h1 className="m-0 text-lg font-semibold">{title}</h1>
                            {detail && <p className="m-0 text-sm text-secondary text-pretty">{detail}</p>}
                        </div>
                        {pullRequestFlowOpen ? (
                            <div className="flex w-full flex-col gap-3" data-attr="oauth-setup-tab-panel-github">
                                <GitHubPullRequestPanel />
                            </div>
                        ) : (
                            <SetupTabInstallOptions />
                        )}
                    </div>
                    {showBottomRow && (
                        <div className="shrink-0 flex flex-wrap items-center justify-center gap-2 px-4 pb-4 sm:px-6">
                            {showReopenApp && (
                                <span className="text-xs text-secondary">
                                    <span>{`${appName} didn't open?`}</span>{' '}
                                    <Link to={redirectUrl} data-attr="oauth-setup-tab-reopen-app">
                                        Open it again
                                    </Link>
                                    <span>.</span>
                                </span>
                            )}
                            {pullRequestFlowOpen && (
                                <LemonButton
                                    type="tertiary"
                                    status="alt"
                                    size="small"
                                    onClick={() => closePullRequestFlow()}
                                    data-attr="oauth-setup-tab-back"
                                >
                                    Back
                                </LemonButton>
                            )}
                            {showDone && (
                                <LemonButton
                                    type="tertiary"
                                    status="alt"
                                    size="small"
                                    onClick={finish}
                                    data-attr="oauth-setup-tab-done"
                                >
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
