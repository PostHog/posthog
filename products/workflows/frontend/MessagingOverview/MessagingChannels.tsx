import { useMountedLogic, useValues } from 'kea'

import { IconCheckCircle, IconWarning } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonSkeleton, LemonTag, Link } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import type { EmailDomainStatusApi } from 'products/integrations/frontend/generated/api.schemas'

import { CHANNEL_COPY } from '../Channels/channelSummary'
import { messagingChannelsLogic } from './messagingChannelsLogic'

const DNS_RECORDS = [
    { label: 'SPF', kinds: ['spf', 'mail_from_spf'] },
    { label: 'DKIM', kinds: ['dkim'] },
    { label: 'DMARC', kinds: ['dmarc'] },
]

function DnsTags({ status }: { status: EmailDomainStatusApi | null | undefined }): JSX.Element {
    if (!status) {
        return <span className="text-xs text-tertiary">Couldn't check the DNS records.</span>
    }
    return (
        <div className="flex flex-wrap gap-1">
            {DNS_RECORDS.map(({ label, kinds }) => {
                const records = status.records.filter((record) => kinds.includes(record.kind))
                // The provider never verifies the apex SPF record, so a published one counts.
                const ok =
                    records.length > 0 &&
                    records.every(
                        (record) => record.status === 'verified' || (record.kind === 'spf' && record.status === 'found')
                    )
                return (
                    <LemonTag key={label} size="small" type={ok ? 'success' : 'warning'}>
                        {`${label} ${ok ? 'verified' : records.length === 0 ? 'not set up' : 'pending'}`}
                    </LemonTag>
                )
            })}
        </div>
    )
}

export function MessagingChannels(): JSX.Element {
    useMountedLogic(messagingChannelsLogic)
    const {
        integrations,
        integrationsLoading,
        domainGroupedEmailIntegrations,
        domainStatuses,
        domainStatusesLoading,
        pushIntegrations,
    } = useValues(messagingChannelsLogic)

    if (integrationsLoading && domainGroupedEmailIntegrations.length === 0) {
        return <LemonSkeleton className="h-32 w-full" />
    }
    if (integrations === null) {
        return (
            <div className="flex flex-col gap-3" data-attr="messaging-overview-channels">
                <h3 className="m-0 text-sm font-semibold">Channels</h3>
                <LemonBanner type="warning">
                    Couldn't load your channels. Check them on the{' '}
                    <Link to={urls.workflows('channels')}>channels page</Link>.
                </LemonBanner>
            </div>
        )
    }

    return (
        <div className="flex flex-col gap-3" data-attr="messaging-overview-channels">
            <h3 className="m-0 text-sm font-semibold">Channels</h3>
            <span className="text-xs font-semibold uppercase text-tertiary">Email domains</span>
            {domainGroupedEmailIntegrations.length === 0 ? (
                <span className="text-xs text-secondary">No email domain yet. Add one to send email.</span>
            ) : (
                <ul className="m-0 flex list-none flex-col gap-2 p-0">
                    {domainGroupedEmailIntegrations.map(({ domain, integrations }) => {
                        const status = domainStatuses[domain]
                        return (
                            <li key={domain} className="flex flex-col gap-1.5 rounded border p-2">
                                <div className="flex items-center gap-2">
                                    {status?.verified ? (
                                        <IconCheckCircle className="shrink-0 text-success" />
                                    ) : (
                                        <IconWarning className="shrink-0 text-warning" />
                                    )}
                                    <span className="min-w-0 flex-1 truncate text-sm font-medium">{domain}</span>
                                    <LemonButton
                                        size="xsmall"
                                        type="secondary"
                                        to={urls.workflowsEmailDomain(integrations[0].id)}
                                        data-attr="messaging-overview-channels-domain"
                                    >
                                        Manage
                                    </LemonButton>
                                </div>
                                {domainStatusesLoading && status === undefined ? (
                                    <LemonSkeleton className="h-5 w-48" />
                                ) : (
                                    <DnsTags status={status} />
                                )}
                            </li>
                        )
                    })}
                </ul>
            )}
            <span className="text-xs font-semibold uppercase text-tertiary">Push</span>
            {pushIntegrations.length === 0 ? (
                <span className="text-xs text-secondary">No push channel yet. Connect APNs or FCM to send push.</span>
            ) : (
                <ul className="m-0 flex list-none flex-col gap-2 p-0">
                    {pushIntegrations.map((integration) => (
                        <li key={integration.id} className="flex items-center gap-2 rounded border p-2">
                            <div className="min-w-0 flex-1">
                                <div className="text-sm font-medium">
                                    {CHANNEL_COPY[integration.kind === 'apns' ? 'apns' : 'firebase'].name}
                                </div>
                                <div className="truncate text-xs text-tertiary">{integration.display_name}</div>
                            </div>
                            <LemonTag size="small" type={integration.errors ? 'danger' : 'success'}>
                                {integration.errors ? 'Needs attention' : 'Connected'}
                            </LemonTag>
                        </li>
                    ))}
                </ul>
            )}
            <LemonButton
                size="small"
                type="secondary"
                to={urls.workflows('channels')}
                className="self-start"
                data-attr="messaging-overview-channels-manage"
            >
                Manage channels
            </LemonButton>
        </div>
    )
}
