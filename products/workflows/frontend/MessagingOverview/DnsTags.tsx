import { LemonTag } from '@posthog/lemon-ui'

import type { EmailDomainStatusApi } from 'products/integrations/frontend/generated/api.schemas'

const DNS_RECORDS = [
    { label: 'SPF', kinds: ['spf', 'mail_from_spf'] },
    { label: 'DKIM', kinds: ['dkim'] },
    { label: 'DMARC', kinds: ['dmarc'] },
]

export function DnsTags({ status }: { status: EmailDomainStatusApi | null | undefined }): JSX.Element {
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
