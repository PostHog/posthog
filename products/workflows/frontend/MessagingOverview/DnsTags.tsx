import { useActions, useValues } from 'kea'

import { LemonButton, LemonTag } from '@posthog/lemon-ui'

import type { EmailDomainStatusApi } from 'products/integrations/frontend/generated/api.schemas'

import { messagingChannelsLogic } from './messagingChannelsLogic'

const DNS_RECORDS = [
    { label: 'SPF', kinds: ['spf', 'mail_from_spf'] },
    { label: 'DKIM', kinds: ['dkim'] },
    { label: 'DMARC', kinds: ['dmarc'] },
]

export function DnsTags({
    domain,
    status,
}: {
    domain: string
    status: EmailDomainStatusApi | null | undefined
}): JSX.Element {
    const { domainsChecking } = useValues(messagingChannelsLogic)
    const { retryDomainStatus } = useActions(messagingChannelsLogic)
    if (!status) {
        return (
            <div className="flex items-center gap-2">
                <span className="text-xs text-tertiary">Couldn't check the DNS records.</span>
                {status === null && (
                    <LemonButton
                        size="xsmall"
                        type="tertiary"
                        loading={domain in domainsChecking}
                        onClick={() => retryDomainStatus(domain)}
                        data-attr="messaging-hub-domain-check-retry"
                    >
                        Retry
                    </LemonButton>
                )}
            </div>
        )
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
