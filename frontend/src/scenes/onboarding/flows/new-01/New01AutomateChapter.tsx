import { useActions, useMountedLogic, useValues } from 'kea'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { urls } from 'scenes/urls'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { new01EvidenceRefreshLogic } from './new01EvidenceRefreshLogic'
import { New01SetupAction } from './New01SetupAction'

export function New01AutomateChapter(): JSX.Element {
    const { providerIntegrations, integrationsLoading } = useValues(integrationsLogic)
    const { loadIntegrations } = useActions(integrationsLogic)
    const channelConnected = providerIntegrations?.some((integration) =>
        ['email', 'slack', 'twilio', 'firebase', 'apns'].includes(integration.kind)
    )
    useMountedLogic(
        new01EvidenceRefreshLogic({
            chapter: 'automate',
            refresh: loadIntegrations,
        })
    )

    return (
        <div>
            <New01SetupAction
                title="Workflows"
                description="Respond to product activity with actions like sending a Slack message when a customer needs help. Connect a channel so workflows can deliver messages."
                label="Configure channels"
                to={urls.workflows('channels')}
                dataAttr="new-01-configure-channels"
                resourceType={AccessControlResourceType.Project}
                accessLevel={AccessControlLevel.Admin}
                status={{
                    state: !providerIntegrations
                        ? integrationsLoading
                            ? 'loading'
                            : 'unknown'
                        : channelConnected
                          ? 'has-data'
                          : 'needs-setup',
                    label: 'Channel connected',
                }}
            />
        </div>
    )
}
