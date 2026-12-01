import { useActions, useValues } from 'kea'

import { IconGithub } from '@posthog/icons'

import { GitHubRepositoryPicker } from 'lib/integrations/GitHubIntegrationHelpers'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonLabel } from 'lib/lemon-ui/LemonLabel/LemonLabel'
import { Spinner } from 'lib/lemon-ui/Spinner'

import { setupStepGitHubLogic } from './setupStepGitHubLogic'

export function GitHubPullRequestPanel(): JSX.Element {
    const {
        integrations,
        integrationsLoading,
        githubIntegration,
        connectGitHubUrl,
        gitHubConnectStarted,
        repository,
        pullRequestRun,
        pullRequestRunLoading,
        pullRequestError,
    } = useValues(setupStepGitHubLogic)
    const { loadIntegrations, gitHubConnectOpened, setRepository, startPullRequest } = useActions(setupStepGitHubLogic)

    return (
        <div className="flex flex-col gap-3" data-attr="oauth-setup-step-panel-github">
            <div className="flex flex-col gap-1">
                <h3 className="text-base font-semibold m-0">Open a pull request</h3>
                <p className="text-sm text-secondary m-0">
                    The setup agent runs in the cloud and opens a pull request that adds PostHog to your code. Review
                    and merge it when you are ready.
                </p>
            </div>
            {integrations === null && integrationsLoading ? (
                <Spinner />
            ) : integrations === null ? (
                <LemonBanner type="error" action={{ children: 'Retry', onClick: () => loadIntegrations() }}>
                    Could not check your GitHub connection. Retry, or choose another way to set up PostHog.
                </LemonBanner>
            ) : pullRequestRun ? (
                <LemonBanner type="success">
                    {`The setup agent started on ${repository}. It opens a pull request there when it finishes.`}
                </LemonBanner>
            ) : githubIntegration ? (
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
            ) : (
                <div className="flex flex-col gap-2 items-start">
                    <LemonButton
                        type="secondary"
                        icon={<IconGithub />}
                        to={connectGitHubUrl}
                        targetBlank
                        disableClientSideRouting
                        onClick={() => gitHubConnectOpened()}
                        data-attr="oauth-setup-step-connect-github"
                    >
                        Connect GitHub
                    </LemonButton>
                    {gitHubConnectStarted ? (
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
        </div>
    )
}
