import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { DataWarehouseSyncWarning } from '~/queries/schema/schema-general'

import { MessageWithInlineCode } from './MessageWithInlineCode'
import { trimRedundantTail } from './warehouseSyncWarnings'

export function WarehouseSyncWarningList({ warnings }: { warnings: DataWarehouseSyncWarning[] }): JSX.Element {
    return (
        <ul className="list-disc pl-5 max-h-28 overflow-y-auto">
            {warnings.map((warning, index) => (
                <li key={`${warning.table_name}-${warning.schema_name}-${index}`}>
                    <MessageWithInlineCode message={trimRedundantTail(warning.message)} />
                    {warning.source_id && (
                        <>
                            {' '}
                            <Link
                                to={urls.dataWarehouseSource(`managed-${warning.source_id}`)}
                                target="_blank"
                                data-attr="warehouse-sync-warning-manage-source"
                            >
                                Manage source
                            </Link>
                        </>
                    )}
                </li>
            ))}
        </ul>
    )
}
