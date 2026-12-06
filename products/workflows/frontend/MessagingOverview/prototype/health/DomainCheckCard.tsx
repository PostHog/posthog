// PROTOTYPE (throwaway): the domain check from prototype/sending-limits-ux, on the project's real email domains.
// A domain with a missing or pending record gets "Fix DNS", which opens it in Channels.
import { useValues } from 'kea'

import { IconArrowRight } from '@posthog/icons'
import { LemonButton, LemonSkeleton, LemonTag } from '@posthog/lemon-ui'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'

import { DnsCheckPills } from '../channels/DnsCheckPills'
import { domainChecks, isDomainVerified } from '../channels/domainChecks'
import { setPrototypeParams } from '../prototypeParams'

export function DomainCheckCard(): JSX.Element {
    const { domainGroupedEmailIntegrations, integrationsLoading } = useValues(integrationsLogic)
    const fixDns = (): void => setPrototypeParams({ section: 'channels', sub: '' }, { push: true })
    return (
        <section
            className="flex flex-col gap-3 rounded-lg border bg-surface-primary p-4"
            data-attr="prototype-domain-check"
        >
            <div className="flex items-center gap-2">
                <h3 className="m-0 text-base font-semibold">Domain check</h3>
                <LemonTag type="caution" size="small">
                    Prototype check
                </LemonTag>
            </div>
            <span className="text-xs text-secondary">
                Mailbox providers trust a domain with SPF, DKIM, DMARC and a custom Mail-from. Live record checks need
                AWS SES, so unverified domains show prototype states here.
            </span>
            {integrationsLoading && domainGroupedEmailIntegrations.length === 0 ? (
                <LemonSkeleton className="h-16" />
            ) : domainGroupedEmailIntegrations.length === 0 ? (
                <div className="flex items-center justify-between gap-2 rounded-md border border-dashed p-3 text-sm">
                    <span className="text-secondary">No email domain yet.</span>
                    <LemonButton size="small" type="secondary" onClick={fixDns}>
                        Add a domain
                    </LemonButton>
                </div>
            ) : (
                <ul className="m-0 flex list-none flex-col divide-y p-0">
                    {domainGroupedEmailIntegrations.map((group) => {
                        const verified = isDomainVerified(group)
                        return (
                            <li key={group.domain} className="flex flex-wrap items-center gap-2 py-2">
                                <span className="min-w-0 truncate font-medium" title={group.domain}>
                                    {group.domain}
                                </span>
                                <DnsCheckPills checks={domainChecks(group)} />
                                {!verified && (
                                    <LemonButton
                                        size="xsmall"
                                        type="primary"
                                        sideIcon={<IconArrowRight />}
                                        className="ml-auto"
                                        onClick={fixDns}
                                        data-attr="prototype-fix-dns"
                                    >
                                        Fix DNS
                                    </LemonButton>
                                )}
                            </li>
                        )
                    })}
                </ul>
            )}
        </section>
    )
}
