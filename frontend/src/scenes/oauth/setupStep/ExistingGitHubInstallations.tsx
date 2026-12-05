import { useActions, useValues } from 'kea'

import { accountLabel } from 'scenes/integrations/components/githubInstallationLabels'
import { GitHubInstallationLink } from 'scenes/integrations/components/GitHubInstallationLink'

import { setupStepGitHubLogic } from './setupStepGitHubLogic'

export function ExistingGitHubInstallations(): JSX.Element | null {
    const { setupProject, gitHubInstallationsToLink, githubAvailableInstallations, linkedGitHubInstallationLoading } =
        useValues(setupStepGitHubLogic)
    const { linkGitHubInstallation } = useActions(setupStepGitHubLogic)

    if (gitHubInstallationsToLink.length === 0) {
        return null
    }

    return (
        <div className="flex flex-wrap items-center gap-2" data-attr="oauth-setup-step-use-github-installation">
            <span className="text-sm">
                {gitHubInstallationsToLink.length > 1
                    ? 'PostHog is already installed on more than one GitHub account.'
                    : `PostHog is already installed on the GitHub account ${accountLabel(gitHubInstallationsToLink[0])}.`}
            </span>
            <GitHubInstallationLink
                installations={gitHubInstallationsToLink}
                loading={linkedGitHubInstallationLoading}
                onLink={(installationId) => {
                    if (installationId) {
                        linkGitHubInstallation(installationId)
                    }
                }}
                projectName={setupProject?.name}
                personalGithubLogin={githubAvailableInstallations?.personal_github_login}
            />
        </div>
    )
}
