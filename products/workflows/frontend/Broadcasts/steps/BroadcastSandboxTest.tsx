import { useActions, useValues } from 'kea'

import { IconSend } from '@posthog/icons'
import { LemonBanner, LemonButton } from '@posthog/lemon-ui'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { projectLogic } from 'scenes/projectLogic'
import { teamLogic } from 'scenes/teamLogic'
import { userLogic } from 'scenes/userLogic'

import { sandboxSenderLogic } from '../../Channels/sandboxSenderLogic'
import { hasDeliverableSender } from '../../Workflows/hogflows/steps/email/emailStepVariants'
import { workflowsEmailSuspensionLogic } from '../../workflowsEmailSuspensionLogic'
import { broadcastTestSendLogic } from '../broadcastTestSendLogic'

export function BroadcastSandboxTest(): JSX.Element | null {
    const { integrations } = useValues(integrationsLogic)
    const { canAdoptSandbox } = useValues(sandboxSenderLogic)
    const { suspensionStatus } = useValues(workflowsEmailSuspensionLogic)
    const { currentTeamId } = useValues(teamLogic)
    const { currentProjectId } = useValues(projectLogic)
    const { user } = useValues(userLogic)
    const { sandboxTestBanner, sandboxTestDisabledReason, sandboxTestResultLoading } = useValues(broadcastTestSendLogic)
    const { sendSandboxTest } = useActions(broadcastTestSendLogic)

    const onlyTestSender = hasDeliverableSender(integrations) === false && canAdoptSandbox
    const canSend = suspensionStatus?.email_sending_suspended === false && currentTeamId === currentProjectId
    if (!onlyTestSender || !canSend) {
        return null
    }

    return (
        <div
            className="flex flex-col gap-2 rounded-lg border border-border bg-surface-primary p-3"
            data-attr="broadcast-sandbox-test"
        >
            <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex min-w-0 flex-1 flex-col">
                    <span className="font-semibold">Send yourself a test from the PostHog test sender</span>
                    <span className="text-secondary text-xs">
                        Only you get it, at {user?.email}. To send this broadcast, set up your own domain.
                    </span>
                </div>
                <LemonButton
                    type="secondary"
                    size="small"
                    icon={<IconSend />}
                    onClick={sendSandboxTest}
                    loading={sandboxTestResultLoading}
                    disabledReason={sandboxTestDisabledReason}
                    data-attr="broadcast-send-sandbox-test"
                >
                    Send me a test
                </LemonButton>
            </div>
            {sandboxTestBanner ? <LemonBanner {...sandboxTestBanner} /> : null}
        </div>
    )
}
