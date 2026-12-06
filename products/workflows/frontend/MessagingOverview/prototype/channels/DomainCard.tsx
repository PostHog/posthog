// PROTOTYPE (throwaway): an email domain with its DNS checks, its records to copy, its 7-day volume, and the real
// sender list below, which keeps "Add sender", "Configure" and verification exactly as they ship.
import { useState } from 'react'

import { IconChevronDown, IconChevronRight, IconLetter } from '@posthog/icons'
import { LemonButton, LemonTable, LemonTag } from '@posthog/lemon-ui'

import { CopyToClipboardInline } from 'lib/components/CopyToClipboard'

import type { EmailIntegrationDomainGroupedType } from '~/types'

import { IntegrationEmailDomainView } from '../../../Channels/IntegrationEmailDomainView'
import { DnsCheckPills } from './DnsCheckPills'
import { CHECK_LABELS, DnsRecordRow, dnsRecordsFor, domainChecks, isDomainVerified } from './domainChecks'

export function DomainCard({
    group,
    volume,
}: {
    group: EmailIntegrationDomainGroupedType
    /** Sends in the last 7 days, null while they load. */
    volume: string | null
}): JSX.Element {
    const verified = isDomainVerified(group)
    const [showRecords, setShowRecords] = useState(!verified)
    return (
        <section
            className="flex flex-col gap-3 rounded-lg border bg-surface-primary p-4"
            data-attr="prototype-domain-card"
        >
            <div className="flex flex-wrap items-center gap-2">
                <IconLetter className="text-xl text-secondary" />
                <h4 className="m-0 min-w-0 truncate text-base font-semibold" title={group.domain}>
                    {group.domain}
                </h4>
                <LemonTag type={verified ? 'success' : 'warning'}>{verified ? 'Verified' : 'Needs DNS'}</LemonTag>
                <DnsCheckPills checks={domainChecks(group)} />
                {!verified && (
                    <LemonTag type="caution" size="small">
                        Prototype states
                    </LemonTag>
                )}
                <span className="ml-auto text-right text-xs text-secondary" data-attr="prototype-domain-volume">
                    <span className="text-sm font-semibold tabular-nums text-primary">{volume ?? '…'}</span> sent in 7
                    days
                </span>
            </div>
            <div>
                <LemonButton
                    size="xsmall"
                    type="tertiary"
                    icon={showRecords ? <IconChevronDown /> : <IconChevronRight />}
                    onClick={() => setShowRecords(!showRecords)}
                    data-attr="prototype-dns-records-toggle"
                >
                    DNS records
                </LemonButton>
                {showRecords && (
                    <div className="mt-2 flex flex-col gap-1" data-attr="prototype-dns-records">
                        <span className="text-xs text-secondary">
                            Sample records in the shape SES asks for. Live values and checks need AWS SES, which this
                            environment can't reach.
                        </span>
                        <LemonTable<DnsRecordRow>
                            size="small"
                            dataSource={dnsRecordsFor(group.domain)}
                            rowKey={(record) => `${record.check}-${record.host}-${record.value}`}
                            columns={[
                                {
                                    title: 'Check',
                                    key: 'check',
                                    render: (_, record) => CHECK_LABELS[record.check],
                                },
                                { title: 'Type', dataIndex: 'type' },
                                {
                                    title: 'Host',
                                    key: 'host',
                                    render: (_, record) => (
                                        <CopyToClipboardInline description="host" className="font-mono text-xs">
                                            {record.host}
                                        </CopyToClipboardInline>
                                    ),
                                },
                                {
                                    title: 'Value',
                                    key: 'value',
                                    render: (_, record) => (
                                        <CopyToClipboardInline
                                            description="value"
                                            className="max-w-[28rem] break-all font-mono text-xs"
                                        >
                                            {record.value}
                                        </CopyToClipboardInline>
                                    ),
                                },
                            ]}
                        />
                    </div>
                )}
            </div>
            <div className="border-t pt-3">
                <IntegrationEmailDomainView integration={group} />
            </div>
        </section>
    )
}
