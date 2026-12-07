import { useActions, useValues } from 'kea'
import { JSX } from 'react'

import { LemonBanner, LemonButton } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import { inboxSetupLogic } from '../../logics/inboxSetupLogic'

export function GithubDisconnectNotice(): JSX.Element | null {
    const { savedState, savedStateLoading } = useValues(inboxSetupLogic)
    const { continueWithoutGithub } = useActions(inboxSetupLogic)
    const disconnectId = savedState?.github_disconnect_id
    if (!disconnectId) {
        return null
    }
    const githubOptionalAvailable = Boolean(savedState.github_optional_available)
    return (
        <LemonBanner type="warning">
            <strong>GitHub was disconnected</strong>
            <p className="mb-2">
                {githubOptionalAvailable
                    ? 'Research and scouts are paused. Continue using project data, or reconnect GitHub to investigate code and open pull requests.'
                    : 'Research and scouts are paused. Reconnect GitHub to resume investigating code and opening pull requests.'}
            </p>
            <div className="flex flex-wrap gap-2">
                {githubOptionalAvailable && (
                    <LemonButton
                        type="primary"
                        size="small"
                        loading={savedStateLoading}
                        disabledReason={
                            savedState.can_confirm_github_disconnect
                                ? undefined
                                : 'Ask a project editor to continue without GitHub.'
                        }
                        data-attr="self-driving-confirm-github-disconnect"
                        onClick={() => continueWithoutGithub(disconnectId)}
                    >
                        Continue without GitHub
                    </LemonButton>
                )}
                <LemonButton
                    type={githubOptionalAvailable ? 'secondary' : 'primary'}
                    size="small"
                    to={urls.settings('environment-integrations', 'integration-github')}
                >
                    Reconnect GitHub
                </LemonButton>
            </div>
        </LemonBanner>
    )
}
