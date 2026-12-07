import { useActions, useMountedLogic, useValues } from 'kea'

import { IconUpload } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonSkeleton, LemonTag, Tooltip } from '@posthog/lemon-ui'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { humanFriendlyNumber } from 'lib/utils/numbers'

import { CHANNEL_COPY } from '../../../Channels/channelSummary'
import { AddEmailSenderModal } from '../../../Channels/EmailDomain/AddEmailSenderModal'
import { pushTokenImportLogic } from '../../../Channels/PushTokenImport/pushTokenImportLogic'
import { SandboxEmailSenderRow } from '../../../Channels/SandboxEmailSenderRow'
import { AddChannelButton } from '../../AddChannelButton'
import { messagingChannelsLogic } from '../../messagingChannelsLogic'
import { useDomainChecks } from '../../useDomainChecks'
import { DomainCard } from './DomainCard'
import { VOLUME_DAYS, domainSends, domainVolumeLogic } from './domainVolumeLogic'

function SummaryTile({ label, value, detail }: { label: string; value: string; detail?: string }): JSX.Element {
    return (
        <div className="flex min-w-0 flex-col gap-0.5 rounded-lg border bg-surface-primary px-3 py-2.5">
            <span className="truncate text-xs text-secondary">{label}</span>
            <span className="text-xl font-semibold tabular-nums">{value}</span>
            {detail && <span className="truncate text-xs text-tertiary">{detail}</span>}
        </div>
    )
}

export function ChannelsSection(): JSX.Element {
    useDomainChecks()
    useMountedLogic(domainVolumeLogic)
    const {
        integrations,
        integrationsLoading,
        domainGroupedEmailIntegrations,
        domainStatuses,
        domainStatusesLoading,
        pushIntegrations,
    } = useValues(messagingChannelsLogic)
    const { volume } = useValues(domainVolumeLogic)
    const { loadIntegrations } = useActions(integrationsLogic)
    const { openImport } = useActions(pushTokenImportLogic)
    const restrictedReason = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })

    const checked = domainGroupedEmailIntegrations.filter(({ domain }) => domainStatuses[domain] !== undefined)
    const verified = checked.filter(({ domain }) => domainStatuses[domain]?.verified).length
    const smsIntegrations = integrations?.filter((integration) => integration.kind === 'twilio') ?? []
    const totalSends =
        volume?.status === 'ready' && !volume.capped
            ? Object.values(volume.byDomain).reduce((total, row) => total + row.sent + row.failed, 0)
            : null

    if (integrations === null && integrationsLoading) {
        return <LemonSkeleton className="h-48 w-full" />
    }
    if (integrations === null) {
        return (
            <LemonBanner
                type="error"
                action={{
                    children: 'Try again',
                    onClick: () => loadIntegrations(),
                    'data-attr': 'messaging-hub-channels-retry',
                }}
            >
                Couldn't load your channels.
            </LemonBanner>
        )
    }

    return (
        <div className="flex flex-col gap-4" data-attr="messaging-hub-channels-section">
            <AddEmailSenderModal />
            <div className="grid grid-cols-2 gap-2 @min-[48rem]/main-content:grid-cols-4">
                <SummaryTile
                    label="Email domains"
                    value={humanFriendlyNumber(domainGroupedEmailIntegrations.length)}
                    detail={
                        domainGroupedEmailIntegrations.length === 0
                            ? undefined
                            : checked.length < domainGroupedEmailIntegrations.length
                              ? 'Checking DNS records'
                              : `${verified} verified`
                    }
                />
                <SummaryTile label="Push" value={humanFriendlyNumber(pushIntegrations.length)} />
                <SummaryTile label="SMS" value={humanFriendlyNumber(smsIntegrations.length)} />
                <Tooltip
                    title={`Transactional email sent in the last ${VOLUME_DAYS} days. Workflow and broadcast email isn't counted here.`}
                >
                    <div>
                        <SummaryTile
                            label="Transactional volume"
                            value={totalSends === null ? '-' : humanFriendlyNumber(totalSends)}
                            detail={
                                volume?.status === 'forbidden'
                                    ? 'Needs access to workflows'
                                    : volume?.status === 'error'
                                      ? "Couldn't load"
                                      : `Last ${VOLUME_DAYS} days`
                            }
                        />
                    </div>
                </Tooltip>
            </div>
            <div className="flex items-center gap-2">
                <h3 className="m-0 text-sm font-semibold">Email</h3>
                <div className="ml-auto">
                    <AddChannelButton size="small" />
                </div>
            </div>
            <SandboxEmailSenderRow />
            {domainGroupedEmailIntegrations.length === 0 ? (
                <span className="text-sm text-secondary">No email domain yet. Add one to send email.</span>
            ) : (
                <ul className="m-0 flex list-none flex-col gap-2 p-0">
                    {domainGroupedEmailIntegrations.map((group) => (
                        <DomainCard
                            key={group.domain}
                            group={group}
                            status={domainStatuses[group.domain]}
                            statusLoading={domainStatusesLoading}
                            sends={domainSends(volume, group.domain)}
                            volumeKnown={volume?.status === 'ready'}
                            restrictedReason={restrictedReason}
                        />
                    ))}
                </ul>
            )}
            <h3 className="m-0 text-sm font-semibold">Push and SMS</h3>
            {pushIntegrations.length + smsIntegrations.length === 0 ? (
                <span className="text-sm text-secondary">No push or SMS channel yet.</span>
            ) : (
                <ul className="m-0 flex list-none flex-col gap-2 p-0">
                    {[...pushIntegrations, ...smsIntegrations].map((integration) => (
                        <li
                            key={integration.id}
                            className="flex items-center gap-3 rounded-lg border bg-surface-primary p-3"
                            data-attr="messaging-hub-channel-row"
                        >
                            <div className="flex min-w-0 flex-1 flex-col">
                                <span className="font-semibold">
                                    {
                                        CHANNEL_COPY[
                                            integration.kind === 'apns'
                                                ? 'apns'
                                                : integration.kind === 'twilio'
                                                  ? 'twilio'
                                                  : 'firebase'
                                        ].name
                                    }
                                </span>
                                <span className="ph-no-capture truncate text-xs text-tertiary">
                                    {integration.display_name}
                                </span>
                            </div>
                            <LemonTag size="small" type={integration.errors ? 'danger' : 'success'}>
                                {integration.errors ? 'Needs attention' : 'Connected'}
                            </LemonTag>
                            {integration.kind !== 'twilio' && (
                                <LemonButton
                                    size="small"
                                    type="secondary"
                                    icon={<IconUpload />}
                                    onClick={() => openImport(integration)}
                                    disabledReason={restrictedReason}
                                    data-attr="messaging-hub-push-import"
                                >
                                    Import devices
                                </LemonButton>
                            )}
                        </li>
                    ))}
                </ul>
            )}
        </div>
    )
}
