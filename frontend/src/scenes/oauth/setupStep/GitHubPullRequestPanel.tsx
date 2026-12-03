import { useActions, useValues } from 'kea'

import { IconGithub } from '@posthog/icons'

import { GitHubRepositoryPicker } from 'lib/integrations/GitHubIntegrationHelpers'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonLabel } from 'lib/lemon-ui/LemonLabel/LemonLabel'
import { Link } from 'lib/lemon-ui/Link'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { accountLabel } from 'scenes/integrations/components/githubInstallationLabels'

import { setupStepGitHubLogic } from './setupStepGitHubLogic'

export function GitHubPullRequestPanel(): JSX.Element {
    const {
        setupProject,
        connectGitHubUrl,
        findGitHubInstallationUrl,
        gitHubInstallationsToLink,
        linkedGitHubInstallationLoading,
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
        loadGitHubIntegrations,
        gitHubConnectOpened,
        gitHubFindOpened,
        linkGitHubInstallation,
        setRepository,
        startPullRequest,
        retryPullRequest,
    } = useActions(setupStepGitHubLogic)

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
                    {gitHubInstallationsToLink.length > 0 && (
                        <div className="flex flex-col gap-2">
                            <span className="text-sm">
                                PostHog is already installed on GitHub. Pick the account to use here.
                            </span>
                            <div className="flex flex-wrap gap-2">
                                {gitHubInstallationsToLink.map((installation) => (
                                    <LemonButton
                                        key={installation.installation_id}
                                        type="secondary"
                                        icon={<IconGithub />}
                                        onClick={() => linkGitHubInstallation(installation.installation_id)}
                                        loading={linkedGitHubInstallationLoading}
                                        data-attr="oauth-setup-step-use-github-installation"
                                    >
                                        {`Use ${accountLabel(installation)}`}
                                    </LemonButton>
                                ))}
                            </div>
                        </div>
                    )}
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
                                onClick={() => loadGitHubIntegrations()}
                                loading={githubIntegrationsLoading}
                                data-attr="oauth-setup-step-check-github"
                            >
                                Check again
                            </LemonButton>
                        </div>
                    ) : (
                        <span className="text-xs text-secondary">GitHub opens in a new tab.</span>
                    )}
                    {gitHubInstallationsToLink.length === 0 && findGitHubInstallationUrl && (
                        <span className="text-xs text-secondary">
                            <span>Already installed the PostHog GitHub App?</span>{' '}
                            <Link
                                to={findGitHubInstallationUrl}
                                target="_blank"
                                disableClientSideRouting
                                onClick={() => gitHubFindOpened()}
                                data-attr="oauth-setup-step-find-github-installation"
                            >
                                Find your installation
                            </Link>
                        </span>
                    )}
                </div>
            )}
        </>
    )
}
