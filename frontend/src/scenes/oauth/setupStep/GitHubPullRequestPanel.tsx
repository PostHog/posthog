import { useActions, useValues } from 'kea'

import { IconGithub } from '@posthog/icons'

import { GitHubRepositoryPicker } from 'lib/integrations/GitHubIntegrationHelpers'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonLabel } from 'lib/lemon-ui/LemonLabel/LemonLabel'
import { Spinner } from 'lib/lemon-ui/Spinner'

import { CONNECT_GITHUB_URL, setupStepGitHubLogic } from './setupStepGitHubLogic'

export function GitHubPullRequestPanel(): JSX.Element {
    const {
        panelState,
        githubIntegration,
        integrationsLoading,
        waitingForGitHub,
        repository,
        pullRequestRunLoading,
        pullRequestError,
    } = useValues(setupStepGitHubLogic)
    const { loadIntegrations, gitHubConnectOpened, setRepository, startPullRequest } = useActions(setupStepGitHubLogic)

    return (
        <>
            {panelState === 'loading' && <Spinner />}
            {panelState === 'error' && (
                <LemonBanner type="error" action={{ children: 'Retry', onClick: () => loadIntegrations() }}>
                    Could not check your GitHub connection. Retry, or choose another way to set up PostHog.
                </LemonBanner>
            )}
            {panelState === 'started' && (
                <LemonBanner type="success">
                    {`The setup agent started on ${repository}. It opens a pull request there when it finishes.`}
                </LemonBanner>
            )}
            {panelState === 'pick_repository' && githubIntegration && (
                <>
                    <div className="flex flex-col gap-2">
                        <LemonLabel>Repository</LemonLabel>
                        <GitHubRepositoryPicker
                            integrationId={githubIntegration.id}
                            value={repository}
                            onChange={setRepository}
                            valueKey="full_name"
                            selectOnlyOption
                        />
                    </div>
                    {pullRequestError && <LemonBanner type="error">{pullRequestError}</LemonBanner>}
                    <LemonButton
                        type="secondary"
                        className="self-start"
                        onClick={() => startPullRequest()}
                        loading={pullRequestRunLoading}
                        disabledReason={!repository ? 'Select a repository first' : undefined}
                        data-attr="oauth-setup-step-open-pull-request"
                    >
                        Open a pull request
                    </LemonButton>
                </>
            )}
            {panelState === 'connect' && (
                <div className="flex flex-col gap-2 items-start">
                    <LemonButton
                        type="secondary"
                        icon={<IconGithub />}
                        to={CONNECT_GITHUB_URL}
                        targetBlank
                        disableClientSideRouting
                        onClick={() => gitHubConnectOpened()}
                        data-attr="oauth-setup-step-connect-github"
                    >
                        Connect GitHub
                    </LemonButton>
                    {waitingForGitHub ? (
                        <div className="flex flex-wrap items-center gap-2">
                            <span className="text-xs text-secondary">
                                Waiting for GitHub. Finish connecting it in the other tab, then come back here.
                            </span>
                            <LemonButton
                                type="tertiary"
                                size="xsmall"
                                onClick={() => loadIntegrations()}
                                loading={integrationsLoading}
                                data-attr="oauth-setup-step-check-github"
                            >
                                Check again
                            </LemonButton>
                        </div>
                    ) : (
                        <span className="text-xs text-secondary">GitHub opens in a new tab.</span>
                    )}
                </div>
            )}
        </>
    )
}
