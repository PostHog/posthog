import { CodeSnippet } from 'lib/components/CodeSnippet'
import { LemonLabel } from 'lib/lemon-ui/LemonLabel'
import { LemonTag, LemonTagType } from 'lib/lemon-ui/LemonTag'

import type { WarehouseHoglakeBackendStatusApi } from 'products/data_warehouse/frontend/generated/api.schemas'

const STATE_TAG_TYPES: Record<WarehouseHoglakeBackendStatusApi['state'], LemonTagType> = {
    pending: 'warning',
    provisioned: 'warning',
    ready: 'success',
    failed: 'danger',
}

function notReadyMessage(hoglake: WarehouseHoglakeBackendStatusApi): string {
    if (hoglake.status_message) {
        return hoglake.status_message
    }
    return hoglake.state === 'failed'
        ? 'Setting up Hoglake failed. Contact support if this keeps happening.'
        : 'Hoglake is not ready yet.'
}

export function HoglakeBackendDetails({ hoglake }: { hoglake: WarehouseHoglakeBackendStatusApi }): JSX.Element {
    return (
        <div className="border rounded p-4 space-y-3" data-attr="managed-warehouse-hoglake-backend">
            <div className="flex flex-wrap items-center gap-2">
                <h3 className="mb-0">Hoglake</h3>
                {hoglake.enabled ? (
                    <LemonTag type={STATE_TAG_TYPES[hoglake.state]}>{hoglake.state.toUpperCase()}</LemonTag>
                ) : (
                    <LemonTag type="muted">DISABLED</LemonTag>
                )}
            </div>
            <div className="@container">
                <div className="grid grid-cols-1 gap-3 @lg:grid-cols-2">
                    <div>
                        <LemonLabel>Ready for queries</LemonLabel>
                        <div>{hoglake.ready ? 'Yes' : 'No'}</div>
                    </div>
                    <div>
                        <LemonLabel>Ready for writes</LemonLabel>
                        <div>{hoglake.write_ready ? 'Yes' : 'No'}</div>
                    </div>
                    <div>
                        <LemonLabel>Catalog</LemonLabel>
                        <CodeSnippet compact thing="Hoglake catalog">
                            {hoglake.trino_catalog}
                        </CodeSnippet>
                    </div>
                    <div>
                        <LemonLabel>Schema</LemonLabel>
                        <CodeSnippet compact thing="Hoglake schema">
                            {hoglake.schema}
                        </CodeSnippet>
                    </div>
                </div>
            </div>
            {hoglake.enabled && !hoglake.ready && <p className="text-muted text-xs mb-0">{notReadyMessage(hoglake)}</p>}
        </div>
    )
}
