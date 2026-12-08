import { useActions, useValues } from 'kea'

import { IconGithub } from '@posthog/icons'

import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'
import { GitHubRepositoryPicker } from 'lib/integrations/GitHubIntegrationHelpers'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonLabel } from 'lib/lemon-ui/LemonLabel/LemonLabel'
import { Link } from 'lib/lemon-ui/Link'
import { Spinner } from 'lib/lemon-ui/Spinner'

import { ExistingGitHubInstallations } from './ExistingGitHubInstallations'
import { FindGitHubInstallationLink } from './FindGitHubInstallationLink'
import { setupStepGitHubLogic } from './setupStepGitHubLogic'

export function GitHubPullRequestPanel(): JSX.Element {
    const {
        surface,
        setupProject,
        connectGitHubUrl,
        panelState,
        githubIntegration,
        githubIntegrationsLoading,
        waitingForGitHub,
        repository,
        pullRequestRun,
        pullRequestRunLoading,
        pullRequestError,
    } = useValues(setupStepGitHubLogic)
    const {
        gitHubPanelOpened,
        loadGitHubIntegrations,
        refreshGitHub,
        gitHubConnectOpened,
        setRepository,
        startPullRequest,
        retryPullRequest,
    } = useActions(setupStepGitHubLogic)

    useOnMountEffect(() => {
        gitHubPanelOpened()
    })

    return (
        <>
            {setupProject && (
                <div className="flex flex-col gap-1">
                    <LemonLabel>PostHog project</LemonLabel>
                    <span className="text-sm">{`${setupProject.name} in ${setupProject.organizationName}`}</span>
                </div>
            )}
            {panelState === 'loading' && <Spinner />}
            {panelState === 'error' && (
                <LemonBanner type="error" action={{ children: 'Retry', onClick: () => loadGitHubIntegrations() }}>
                    Could not check your GitHub connection. Retry, or choose another way to set up PostHog.
                </LemonBanner>
            )}
            {panelState === 'started' && (
                <LemonBanner type="success">
                    {`The setup agent started on ${repository}. It opens a pull request there when it finishes.`}
                </LemonBanner>
            )}
            {panelState === 'failed' && (
                <LemonBanner
                    type="error"
                    action={{
                        children: 'Retry',
                        onClick: () => retryPullRequest(),
                        loading: pullRequestRunLoading,
                        'data-attr': 'oauth-setup-step-retry-pull-request',
                    }}
                >
                    <span>{pullRequestError ?? `The setup agent could not start on ${repository}.`}</span>{' '}
                    {pullRequestRun?.url && (
                        <Link to={pullRequestRun.url} target="_blank">
                            See your setup runs
                        </Link>
                    )}
                </LemonBanner>
            )}
            {panelState === 'pick_repository' && githubIntegration && (
                <>
                    <div className="flex flex-col gap-2">
                        <LemonLabel>Repository</LemonLabel>
                        <GitHubRepositoryPicker
                            integrationId={githubIntegration.id}
                            projectId={setupProject?.id}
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
            {panelState === 'connect' && connectGitHubUrl && (
                <div className="flex flex-col gap-2 items-start">
                    <ExistingGitHubInstallations />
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
                    {waitingForGitHub ? (
                        <div className="flex flex-wrap items-center gap-2">
                            <span className="text-xs text-secondary">
                                Waiting for GitHub. Finish connecting it in the other tab, then come back here.
                            </span>
                            <LemonButton
                                type="tertiary"
                                size="xsmall"
                                onClick={() => refreshGitHub()}
                                loading={githubIntegrationsLoading}
                                data-attr="oauth-setup-step-check-github"
                            >
                                Check again
                            </LemonButton>
                        </div>
                    ) : (
                        surface === 'oauth_setup_step' && (
                            <span className="text-xs text-secondary">GitHub opens in a new tab.</span>
                        )
                    )}
                    <FindGitHubInstallationLink />
                </div>
            )}
        </>
    )
}
