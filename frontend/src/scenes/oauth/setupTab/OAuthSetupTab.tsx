import { BindLogic, useValues } from 'kea'

import { cn } from 'lib/utils/css-classes'

import { GitHubPullRequestPanel } from '../setupStep/GitHubPullRequestPanel'
import { setupStepGitHubLogic } from '../setupStep/setupStepGitHubLogic'
import { type OAuthSetupTabLogicProps, oauthSetupTabLogic } from './oauthSetupTabLogic'
import { SetupTabFooter } from './SetupTabFooter'
import { SetupTabHeading } from './SetupTabHeading'
import { SetupTabInstallOptions } from './SetupTabInstallOptions'

export type OAuthSetupTabProps = OAuthSetupTabLogicProps & {
    redirectUrl?: string
}

export function OAuthSetupTab({ redirectUrl, ...logicProps }: OAuthSetupTabProps): JSX.Element {
    const logic = oauthSetupTabLogic(logicProps)
    const { placement, appName, setupProject, eventProperties, pullRequestFlowOpen } = useValues(logic)

    const reopenAppUrl = placement === 'same_tab' && !pullRequestFlowOpen && appName ? redirectUrl : undefined
    const showDone = placement === 'new_tab'
    const showFooter = !!reopenAppUrl || pullRequestFlowOpen || showDone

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
                            showFooter ? 'pb-3' : 'pb-6'
                        )}
                    >
                        <SetupTabHeading />
                        {pullRequestFlowOpen ? (
                            <div className="flex w-full flex-col gap-3" data-attr="oauth-setup-tab-panel-github">
                                <GitHubPullRequestPanel />
                            </div>
                        ) : (
                            <SetupTabInstallOptions />
                        )}
                    </div>
                    {showFooter && (
                        <SetupTabFooter
                            appName={appName}
                            reopenAppUrl={reopenAppUrl}
                            showBack={pullRequestFlowOpen}
                            showDone={showDone}
                        />
                    )}
                </div>
            </BindLogic>
        </BindLogic>
    )
}
