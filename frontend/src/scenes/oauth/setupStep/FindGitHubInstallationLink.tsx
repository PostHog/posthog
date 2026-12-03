import { useActions, useValues } from 'kea'

import { Link } from 'lib/lemon-ui/Link'

import { setupStepGitHubLogic } from './setupStepGitHubLogic'

export function FindGitHubInstallationLink(): JSX.Element | null {
    const { findGitHubInstallationUrl, showFindGitHubInstallation } = useValues(setupStepGitHubLogic)
    const { gitHubFindOpened } = useActions(setupStepGitHubLogic)

    if (!showFindGitHubInstallation || !findGitHubInstallationUrl) {
        return null
    }

    return (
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
    )
}
