import { useActions, useValues } from 'kea'

import { LemonCheckbox, LemonTag, Spinner } from '@posthog/lemon-ui'

import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { LemonMarkdown } from 'lib/lemon-ui/LemonMarkdown'
import { urls } from 'scenes/urls'

import { SourceIcon } from '../../shared/components/SourceIcon'
import { type DetectedSourceRow, sourceConnectIndexLogic } from './sourceConnectIndexLogic'

export function SourceConnectIndexRow({ row }: { row: DetectedSourceRow }): JSX.Element {
    const { selectedSourceTypes, creatingSourceType, createErrors, pendingSourceTypes } =
        useValues(sourceConnectIndexLogic)
    const { toggleSelected } = useActions(sourceConnectIndexLogic)
    const label = row.config.label ?? row.config.name
    const creating = creatingSourceType === row.sourceType
    const error = createErrors[row.sourceType]

    return (
        <div className="flex flex-col gap-2 border rounded p-3 bg-surface-primary">
            <div className="flex items-start gap-3">
                <LemonCheckbox
                    checked={row.connected || selectedSourceTypes.includes(row.sourceType)}
                    onChange={() => toggleSelected(row.sourceType)}
                    disabledReason={
                        row.connected
                            ? `${label} is already connected`
                            : creating || pendingSourceTypes.length > 0
                              ? 'Finish connecting the sources you picked first'
                              : undefined
                    }
                    aria-label={`Connect ${label}`}
                    data-attr="warehouse-connect-index-checkbox"
                    className="mt-1"
                />
                <SourceIcon type={row.config.name} size="small" />
                <div className="flex flex-col gap-1 min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                        <span className="font-semibold">{label}</span>
                        {row.connected ? (
                            <LemonTag type="success">Connected</LemonTag>
                        ) : creating ? (
                            <LemonTag type="muted" icon={<Spinner />}>
                                Creating source
                            </LemonTag>
                        ) : pendingSourceTypes.includes(row.sourceType) ? (
                            <LemonTag type="highlight">Up next</LemonTag>
                        ) : null}
                    </div>
                    {row.config.caption && (
                        <LemonMarkdown className="text-sm text-secondary line-clamp-3" lowKeyHeadings>
                            {row.config.caption}
                        </LemonMarkdown>
                    )}
                </div>
            </div>
            {error && (
                <LemonBanner
                    type="error"
                    action={{
                        children: 'Connect again',
                        to: urls.dataWarehouseSourceConnect(row.sourceType),
                    }}
                >
                    {error}
                </LemonBanner>
            )}
        </div>
    )
}
