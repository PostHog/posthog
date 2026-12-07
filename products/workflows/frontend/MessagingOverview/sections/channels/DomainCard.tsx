import { useActions } from 'kea'
import { useState } from 'react'

import { IconCheckCircle, IconChevronDown, IconChevronRight, IconGear, IconPlus, IconWarning } from '@posthog/icons'
import { LemonButton, LemonSkeleton, Tooltip } from '@posthog/lemon-ui'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { humanFriendlyNumber } from 'lib/utils/numbers'
import { urls } from 'scenes/urls'

import type { EmailIntegrationDomainGroupedType } from '~/types'

import type { EmailDomainStatusApi } from 'products/integrations/frontend/generated/api.schemas'

import { addEmailSenderLogic } from '../../../Channels/EmailDomain/addEmailSenderLogic'
import { DnsRecordRows } from '../../../Channels/EmailDomain/components/DnsRecordRows'
import { DnsTags } from '../../DnsTags'

export function DomainCard({
    group,
    status,
    statusLoading,
    sends,
    volumeKnown,
    restrictedReason,
}: {
    group: EmailIntegrationDomainGroupedType
    /** Undefined until its check runs, null when the check failed. */
    status: EmailDomainStatusApi | null | undefined
    statusLoading: boolean
    /** Transactional sends from this domain, or null when the count isn't known. */
    sends: number | null
    volumeKnown: boolean
    restrictedReason: string | null
}): JSX.Element {
    const { openSetupModal } = useActions(integrationsLogic)
    const { openAddSender } = useActions(addEmailSenderLogic)
    const [expanded, setExpanded] = useState(false)
    const { domain, integrations } = group

    return (
        <li className="flex flex-col rounded-lg border bg-surface-primary" data-attr="messaging-hub-domain-card">
            <div className="flex flex-wrap items-center gap-3 p-3">
                <LemonButton
                    size="small"
                    icon={expanded ? <IconChevronDown /> : <IconChevronRight />}
                    onClick={() => setExpanded(!expanded)}
                    aria-label={expanded ? 'Hide DNS records' : 'Show DNS records'}
                    data-attr="messaging-hub-domain-card-toggle"
                />
                {status?.verified ? (
                    <IconCheckCircle className="shrink-0 text-lg text-success" />
                ) : status === undefined ? null : (
                    <IconWarning className="shrink-0 text-lg text-warning" />
                )}
                <div className="flex min-w-0 flex-1 flex-col">
                    <span className="ph-no-capture truncate font-semibold">{domain}</span>
                    {statusLoading && status === undefined ? (
                        <LemonSkeleton className="h-5 w-48" />
                    ) : status === undefined ? (
                        <span className="text-xs text-tertiary">Not checked yet.</span>
                    ) : (
                        <DnsTags domain={domain} status={status} />
                    )}
                </div>
                <Tooltip title="Transactional email sent from this domain in the last 30 days. Workflow and broadcast email isn't counted here.">
                    <div className="flex flex-col items-end">
                        <span className="font-semibold tabular-nums">
                            {sends === null ? '-' : humanFriendlyNumber(sends)}
                        </span>
                        <span className="text-xs text-tertiary">
                            {volumeKnown && sends === null ? 'Not among the busiest domains' : 'Transactional, 30 days'}
                        </span>
                    </div>
                </Tooltip>
                <div className="flex items-center gap-1">
                    <LemonButton
                        size="small"
                        type="secondary"
                        icon={<IconPlus />}
                        onClick={() => openAddSender(domain, 'domain_row')}
                        disabledReason={restrictedReason}
                        data-attr="messaging-hub-domain-add-sender"
                    >
                        Add sender
                    </LemonButton>
                    <LemonButton
                        size="small"
                        type="tertiary"
                        to={urls.workflowsEmailDomain(integrations[0].id)}
                        data-attr="messaging-hub-domain-manage"
                    >
                        Manage
                    </LemonButton>
                </div>
            </div>
            <ul className="m-0 flex list-none flex-col border-t p-0">
                {integrations.map((integration) => (
                    <li key={integration.id} className="flex items-center gap-2 px-4 py-1.5 text-sm">
                        <span className="ph-no-capture min-w-0 flex-1 truncate">
                            {`${integration.config?.name ?? ''} <${integration.config?.email ?? integration.display_name}>`}
                        </span>
                        <LemonButton
                            size="xsmall"
                            type="tertiary"
                            icon={<IconGear />}
                            onClick={() => openSetupModal(integration, 'email')}
                            disabledReason={restrictedReason}
                            data-attr="messaging-hub-domain-configure-sender"
                        >
                            Configure
                        </LemonButton>
                    </li>
                ))}
            </ul>
            {expanded && (
                <div className="border-t p-3" data-attr="messaging-hub-domain-records">
                    {status ? (
                        <DnsRecordRows records={status.records} showStatus />
                    ) : (
                        <span className="text-sm text-secondary">
                            {status === null
                                ? "Couldn't check the DNS records. Open the domain to see them."
                                : 'The DNS records show once the check runs.'}
                        </span>
                    )}
                </div>
            )}
        </li>
    )
}
