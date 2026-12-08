import { IconChevronDown } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { LemonMenu } from 'lib/lemon-ui/LemonMenu'

import type { GitHubAvailableInstallationApi } from 'products/integrations/frontend/generated/api.schemas'

import { accountLabel, sourceLabel } from './githubInstallationLabels'

export interface GitHubInstallationLinkProps {
    installations: GitHubAvailableInstallationApi[]
    personalGithubLogin?: string | null
    onVisibilityChange?: (visible: boolean) => void
    loading: boolean
    onLink: (installationId?: string) => void
    /** Named on the button, so it's clear which project the install lands in. */
    projectName?: string
    emphasizeInstallation?: boolean
}

export function GitHubInstallationLink({
    installations,
    loading,
    onLink,
    projectName,
    emphasizeInstallation = false,
    personalGithubLogin,
    onVisibilityChange,
}: GitHubInstallationLinkProps): JSX.Element | null {
    if (installations.length === 0) {
        return null
    }

    if (installations.length === 1) {
        // Always name the installation, even when there's only one to pick. Omitting it asks the
        // backend to auto-resolve from a sibling project, which an orphan installation has none of.
        return (
            <LemonButton
                type={emphasizeInstallation ? 'primary' : 'secondary'}
                size="small"
                loading={loading}
                onClick={() => onLink(installations[0].installation_id)}
            >
                {emphasizeInstallation
                    ? `Connect ${accountLabel(installations[0])}`
                    : `Connect to ${projectName ?? 'this project'}`}
            </LemonButton>
        )
    }

    return (
        <LemonMenu
            onVisibilityChange={onVisibilityChange}
            items={installations.map((installation) => ({
                key: installation.installation_id,
                label: (
                    <span className="flex flex-col items-start">
                        <span>{accountLabel(installation)}</span>
                        <span className="text-xs text-secondary">{sourceLabel(installation, personalGithubLogin)}</span>
                    </span>
                ),
                disabledReason: loading ? 'Connecting an account' : undefined,
                onClick: () => onLink(installation.installation_id),
            }))}
        >
            <LemonButton
                type={emphasizeInstallation ? 'primary' : 'secondary'}
                size="small"
                loading={loading}
                sideIcon={<IconChevronDown />}
            >
                {emphasizeInstallation ? 'Choose an existing installation' : 'Choose an account'}
            </LemonButton>
        </LemonMenu>
    )
}
