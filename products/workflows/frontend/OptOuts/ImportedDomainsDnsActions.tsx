import { useActions, useValues } from 'kea'

import { IconCopy, IconDownload, IconRefresh } from '@posthog/icons'
import { LemonButton, lemonToast } from '@posthog/lemon-ui'

import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { downloadFile } from 'lib/utils/dom'

import { dnsRecordsAsText, dnsRecordsAsZoneFile } from './importedDomainRecords'
import { providerImportLogic } from './providerImportLogic'

/** Actions for every domain the import added: check them again, or copy or download the records still to publish. */
export function ImportedDomainsDnsActions(): JSX.Element | null {
    const { importedDomainSenders, importedDomainStatusesLoading, importedDomainRecords } =
        useValues(providerImportLogic)
    const { loadImportedDomainStatuses } = useActions(providerImportLogic)

    if (importedDomainSenders.length === 0) {
        return null
    }

    const copyAll = async (): Promise<void> => {
        if (await copyToClipboard(dnsRecordsAsText(importedDomainRecords), 'DNS records', { silent: true })) {
            lemonToast.success('Copied the DNS records still to publish')
        }
    }
    const downloadZoneFile = (): void => {
        downloadFile(
            new File([dnsRecordsAsZoneFile(importedDomainRecords)], 'posthog-email-dns-records.zone', {
                type: 'text/plain',
            })
        )
    }

    return (
        <div className="ml-6 flex flex-col gap-2 text-xs" data-attr="imported-domains-dns">
            {importedDomainRecords.length > 0 ? (
                <span className="text-secondary">
                    Publish each domain's records at your DNS host. Keep your old provider's records until nothing sends
                    through it.
                </span>
            ) : null}
            <div className="flex flex-wrap gap-2">
                <LemonButton
                    size="small"
                    type="secondary"
                    icon={<IconRefresh />}
                    loading={importedDomainStatusesLoading}
                    onClick={() => loadImportedDomainStatuses(true)}
                    data-attr="imported-domains-check-again"
                >
                    Check again
                </LemonButton>
                {importedDomainRecords.length > 0 ? (
                    <>
                        <LemonButton
                            size="small"
                            type="secondary"
                            icon={<IconCopy />}
                            onClick={() => void copyAll()}
                            data-attr="imported-domains-copy-all"
                        >
                            Copy all
                        </LemonButton>
                        <LemonButton
                            size="small"
                            type="secondary"
                            icon={<IconDownload />}
                            onClick={downloadZoneFile}
                            tooltip="A BIND zone file, which most DNS hosts can import. It leaves out records you already published and the SPF records, so add or update your SPF records yourself."
                            data-attr="imported-domains-download-zone-file"
                        >
                            Download zone file
                        </LemonButton>
                    </>
                ) : null}
            </div>
        </div>
    )
}
