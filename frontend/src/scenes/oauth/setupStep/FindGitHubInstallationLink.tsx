import { useActions, useValues } from 'kea'

import { Link } from 'lib/lemon-ui/Link'

import { setupStepGitHubLogic } from './setupStepGitHubLogic'

export function FindGitHubInstallationLink(): JSX.Element | null {
    const { surface, showFindGitHubInstallation, findingGitHubInstallation } = useValues(setupStepGitHubLogic)
    const { findGitHubInstallation } = useActions(setupStepGitHubLogic)

    if (!showFindGitHubInstallation) {
        return null
    }

    return (
        <span className="text-xs text-secondary">
            <span>
                {surface === 'oauth_setup_tab' ? 'Already installed?' : 'Already installed the PostHog GitHub App?'}
            </span>{' '}
            <Link
                onClick={() => findGitHubInstallation()}
                disabled={findingGitHubInstallation}
                data-attr="oauth-setup-step-find-github-installation"
            >
                Find your installation
            </Link>
        </span>
    )
}
