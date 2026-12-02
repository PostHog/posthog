import { IconWarning } from '@posthog/icons'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonDropdown } from 'lib/lemon-ui/LemonDropdown'
import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { MessageWithInlineCode } from '~/queries/nodes/DataNode/MessageWithInlineCode'
import { WarehouseSyncWarningList } from '~/queries/nodes/DataNode/WarehouseSyncWarningList'
import { trimRedundantTail, warehouseSyncWarnings } from '~/queries/nodes/DataNode/warehouseSyncWarnings'
import {
    AccessControlFilterWarning,
    DataWarehouseSyncWarning,
    HogQLQueryResponse,
} from '~/queries/schema/schema-general'

const CHECK_SOURCE_TAIL = /\s*Check the data warehouse source for details\.?\s*$/i

function syncWarningText(warning: DataWarehouseSyncWarning): string {
    const message = trimRedundantTail(warning.message)
    return warning.source_id ? message.replace(CHECK_SOURCE_TAIL, '') : message
}

export function QueryTrustNotice({ warnings }: { warnings?: HogQLQueryResponse['warnings'] }): JSX.Element | null {
    const [firstSyncWarning, ...otherSyncWarnings] = warehouseSyncWarnings(warnings)
    const accessControlWarnings = (warnings ?? []).filter(
        (warning): warning is AccessControlFilterWarning => warning.type === 'access_control'
    )
    if (!firstSyncWarning && accessControlWarnings.length === 0) {
        return null
    }

    return (
        <div
            className="flex items-start gap-2 px-3 py-1.5 border-b text-xs bg-fill-warning-highlight shrink-0"
            data-attr="sql-editor-output-pane-trust-notice"
        >
            <IconWarning className="text-warning text-sm shrink-0" />
            <div className="flex flex-col gap-0.5 min-w-0">
                {firstSyncWarning && (
                    <div className="flex gap-2 min-w-0" data-attr="sql-editor-output-pane-sync-warnings">
                        <span className="line-clamp-2" title={firstSyncWarning.message}>
                            <MessageWithInlineCode message={syncWarningText(firstSyncWarning)} />
                        </span>
                        {firstSyncWarning.source_id && (
                            <Link
                                className="shrink-0"
                                to={urls.dataWarehouseSource(`managed-${firstSyncWarning.source_id}`)}
                                target="_blank"
                                data-attr="warehouse-sync-warning-manage-source"
                            >
                                Manage source
                            </Link>
                        )}
                        {otherSyncWarnings.length > 0 && (
                            <LemonDropdown
                                overlay={
                                    <div className="p-2 max-w-120 text-xs">
                                        <WarehouseSyncWarningList warnings={otherSyncWarnings} />
                                    </div>
                                }
                            >
                                <LemonButton
                                    size="xsmall"
                                    type="tertiary"
                                    noPadding
                                    className="shrink-0"
                                    data-attr="sql-editor-output-pane-more-sync-warnings"
                                >
                                    {`+${otherSyncWarnings.length} more`}
                                </LemonButton>
                            </LemonDropdown>
                        )}
                    </div>
                )}
                {accessControlWarnings.map((warning, index) => (
                    <span
                        key={index}
                        className="line-clamp-2"
                        title={warning.message}
                        data-attr="sql-editor-output-pane-access-control-warnings"
                    >
                        {warning.message}
                    </span>
                ))}
            </div>
        </div>
    )
}
