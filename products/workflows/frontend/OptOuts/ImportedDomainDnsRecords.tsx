import { useValues } from 'kea'

import { LemonTable, LemonTag, Spinner } from '@posthog/lemon-ui'
import type { LemonTagType } from '@posthog/lemon-ui'

import type {
    EmailDomainSetupStatusEnumApi,
    EmailDomainStatusApi,
    EmailDomainStatusRecordApi,
} from 'products/integrations/frontend/generated/api.schemas'
import { RECORD_KIND_HINT } from 'products/workflows/frontend/Channels/EmailDomain/components/DnsRecordRows'

import { providerImportLogic } from './providerImportLogic'

const DOMAIN_STATUS: Record<EmailDomainSetupStatusEnumApi, { label: string; type: LemonTagType }> = {
    not_started: { label: 'Waiting for DNS records', type: 'default' },
    pending: { label: 'Waiting for DNS records', type: 'default' },
    records_found: { label: 'Records found, checking', type: 'highlight' },
    verified: { label: 'Press Check again to finish', type: 'highlight' },
    temporary_failure: { label: "Can't see the records yet", type: 'warning' },
    failed: { label: 'Verification failed, check again', type: 'danger' },
}

const RECORD_STATUS: Record<EmailDomainStatusRecordApi['status'], string> = {
    pending: 'Not found yet',
    found: 'Found',
    verified: 'Verified',
}

function domainStatusTag(status: EmailDomainStatusApi | undefined): JSX.Element {
    if (!status) {
        return <LemonTag>Unknown</LemonTag>
    }
    if (status.verified) {
        return <LemonTag type="success">Verified</LemonTag>
    }
    const { label, type } = DOMAIN_STATUS[status.status]
    return <LemonTag type={type}>{label}</LemonTag>
}

/** One imported domain's verification status and the DNS records it still needs, shown under its row in the import result. */
export function ImportedDomainDnsRecords({ integrationId }: { integrationId: number }): JSX.Element {
    const { importedDomainStatuses } = useValues(providerImportLogic)

    if (importedDomainStatuses === null) {
        return (
            <div className="py-1">
                <Spinner />
            </div>
        )
    }
    const status = importedDomainStatuses[integrationId]

    return (
        <div className="flex flex-col gap-1 pt-1" data-attr="imported-domain-records">
            <div className="flex items-center gap-2 text-xs">
                <span className="text-secondary">Verification</span>
                {domainStatusTag(status)}
            </div>
            {status && !status.verified && status.records.length > 0 ? (
                <LemonTable<EmailDomainStatusRecordApi>
                    size="small"
                    dataSource={status.records}
                    rowKey={(record) => `${record.type}-${record.hostname}-${record.value}`}
                    columns={[
                        { title: 'Type', dataIndex: 'type' },
                        {
                            title: 'Name',
                            render: (_, record) => <code className="text-xs break-all">{record.hostname}</code>,
                        },
                        {
                            title: 'Value',
                            render: (_, record) => (
                                <div className="space-y-1">
                                    <code className="text-xs break-all">
                                        {record.priority != null ? `${record.priority} ` : ''}
                                        {record.value}
                                    </code>
                                    {RECORD_KIND_HINT[record.kind] ? (
                                        <div className="text-xs text-secondary">{RECORD_KIND_HINT[record.kind]}</div>
                                    ) : null}
                                </div>
                            ),
                        },
                        { title: 'Status', render: (_, record) => RECORD_STATUS[record.status] },
                    ]}
                />
            ) : null}
        </div>
    )
}
