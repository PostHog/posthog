import { useActions, useValues } from 'kea'

import { IconCheckCircle, IconWarning } from '@posthog/icons'
import { LemonButton, LemonSkeleton } from '@posthog/lemon-ui'

import { DnsTags } from '../../DnsTags'
import { messagingChannelsLogic } from '../../messagingChannelsLogic'
import { messagingOverviewLogic } from '../../messagingOverviewLogic'
import { useDomainChecks } from '../../useDomainChecks'

/** The DNS checks of every sending domain. They run when this card mounts, not before. */
export function DomainCheckCard(): JSX.Element {
    useDomainChecks()
    const { integrations, integrationsLoading, domainGroupedEmailIntegrations, domainStatuses, domainStatusesLoading } =
        useValues(messagingChannelsLogic)
    const { setSection } = useActions(messagingOverviewLogic)

    return (
        <section
            className="flex min-w-0 flex-col gap-2 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-hub-domain-checks"
        >
            <div className="flex items-center gap-2">
                <h3 className="m-0 text-sm font-semibold">Domain checks</h3>
                <LemonButton
                    size="xsmall"
                    type="tertiary"
                    className="ml-auto"
                    onClick={() => setSection('channels')}
                    data-attr="messaging-hub-domain-checks-channels"
                >
                    Channels
                </LemonButton>
            </div>
            {integrationsLoading && domainGroupedEmailIntegrations.length === 0 ? (
                <LemonSkeleton className="h-16 w-full" />
            ) : integrations === null ? (
                <span className="text-xs text-secondary">Couldn't load your sending domains.</span>
            ) : domainGroupedEmailIntegrations.length === 0 ? (
                <span className="text-xs text-secondary">No email domain yet. Add one to send email.</span>
            ) : (
                <ul className="m-0 flex list-none flex-col gap-2 p-0">
                    {domainGroupedEmailIntegrations.map(({ domain }) => {
                        const status = domainStatuses[domain]
                        return (
                            <li key={domain} className="flex flex-col gap-1">
                                <div className="flex items-center gap-2">
                                    {status?.verified ? (
                                        <IconCheckCircle className="shrink-0 text-success" />
                                    ) : status === undefined ? null : (
                                        <IconWarning className="shrink-0 text-warning" />
                                    )}
                                    <span className="ph-no-capture min-w-0 truncate text-sm font-medium">{domain}</span>
                                </div>
                                {domainStatusesLoading && status === undefined ? (
                                    <LemonSkeleton className="h-5 w-48" />
                                ) : (
                                    <DnsTags domain={domain} status={status} />
                                )}
                            </li>
                        )
                    })}
                </ul>
            )}
        </section>
    )
}
