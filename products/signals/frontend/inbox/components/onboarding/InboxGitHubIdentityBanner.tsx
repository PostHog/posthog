import { useActions, useValues } from 'kea'

import { IconGithub, IconX } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { inboxPendingGitHubIdentityLogic } from '../../logics/inboxPendingGitHubIdentityLogic'

export function InboxGitHubIdentityBanner(): JSX.Element | null {
    const { pendingSelf, responding, dismissedMappingIds } = useValues(inboxPendingGitHubIdentityLogic)
    const { confirmSelfMapping, rejectSelfMapping, dismissSelfBanner } = useActions(inboxPendingGitHubIdentityLogic)

    if (!pendingSelf || Boolean(dismissedMappingIds[pendingSelf.id])) {
        return null
    }

    const reasonText =
        pendingSelf.reason.trim() || 'Confirming links your GitHub handle for pull request reviews and team role sync.'

    return (
        <div className="mx-4 mb-3 mt-2 flex flex-col gap-2 rounded-lg border border-dashed border-primary bg-bg-light p-4">
            <div className="-my-1 flex items-center gap-2">
                <IconGithub className="size-4 shrink-0 text-default" />
                <h4 className="m-0 flex-1 text-sm font-semibold">Confirm your GitHub account</h4>
                <LemonButton
                    size="xsmall"
                    icon={<IconX />}
                    tooltip="Dismiss for now"
                    aria-label="Dismiss GitHub account prompt"
                    disabledReason={responding ? 'Saving your response' : undefined}
                    onClick={() => dismissSelfBanner(pendingSelf.id)}
                    data-attr="inbox-github-identity-dismiss"
                />
            </div>
            <p className="mb-0.5 text-sm text-tertiary">
                <span>Are you&nbsp;</span>
                <span className="font-mono text-default" translate="no">
                    @{pendingSelf.github_login}
                </span>
                <span>&nbsp;on GitHub?&nbsp;</span>
                <span>{reasonText}</span>
            </p>
            <div className="flex flex-wrap items-center gap-2">
                <LemonButton
                    type="primary"
                    size="small"
                    loading={responding}
                    onClick={confirmSelfMapping}
                    data-attr="inbox-github-identity-confirm"
                >
                    Confirm
                </LemonButton>
                <LemonButton
                    type="secondary"
                    size="small"
                    disabledReason={responding ? 'Saving your response' : undefined}
                    onClick={rejectSelfMapping}
                    data-attr="inbox-github-identity-reject"
                >
                    Not me
                </LemonButton>
            </div>
        </div>
    )
}
