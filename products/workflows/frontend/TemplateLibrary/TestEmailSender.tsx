import { useActions, useValues } from 'kea'

import { IconExternal } from '@posthog/icons'
import { LemonButton, LemonSelect, Spinner } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import { MessageTemplateLogicProps } from './messageTemplateLogic'
import { messageTemplateTestSendLogic } from './messageTemplateTestSendLogic'

export function TestEmailSender(props: MessageTemplateLogicProps): JSX.Element {
    const logic = messageTemplateTestSendLogic(props)
    const { senderIntegrationId, emailIntegrations, integrationsLoading, usesTestSender } = useValues(logic)
    const { setSenderIntegrationId } = useActions(logic)

    if (integrationsLoading && emailIntegrations.length === 0) {
        return <Spinner />
    }
    if (usesTestSender) {
        return (
            <div className="flex flex-col gap-1">
                <span>PostHog test sender</span>
                <span className="text-secondary text-xs">
                    Delivers only to verified members of your organization. Variables show their names.
                </span>
            </div>
        )
    }
    if (emailIntegrations.length > 0) {
        return (
            <LemonSelect
                value={senderIntegrationId}
                onChange={(id) => setSenderIntegrationId(id)}
                options={emailIntegrations.map((integration) => ({
                    label: integration.display_name,
                    value: integration.id,
                }))}
                data-attr="send-test-email-sender"
                fullWidth
            />
        )
    }
    return (
        <div className="flex gap-2 items-center">
            <span className="text-muted">No email senders configured yet</span>
            <LemonButton
                size="small"
                type="secondary"
                to={urls.workflows('channels')}
                targetBlank
                icon={<IconExternal />}
            >
                Connect email sender
            </LemonButton>
        </div>
    )
}
