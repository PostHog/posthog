import { useActions, useValues } from 'kea'

import { IconCheckCircle } from '@posthog/icons'
import { LemonCheckbox, LemonTag } from '@posthog/lemon-ui'

import { LemonMarkdown } from 'lib/lemon-ui/LemonMarkdown'

import { SourceIcon } from '../../shared/components/SourceIcon'
import { type DetectedSourceRow, sourceConnectIndexLogic } from './sourceConnectIndexLogic'

export function SourceConnectIndexRow({ row }: { row: DetectedSourceRow }): JSX.Element {
    const { selectedSourceTypes, pendingSourceTypes } = useValues(sourceConnectIndexLogic)
    const { toggleSelected } = useActions(sourceConnectIndexLogic)
    const { label } = row

    return (
        <div className="flex items-start gap-3 border rounded p-3 bg-surface-primary">
            {row.connected ? (
                <IconCheckCircle className="text-success text-base mt-1 shrink-0" />
            ) : (
                <LemonCheckbox
                    checked={selectedSourceTypes.includes(row.sourceType)}
                    onChange={() => toggleSelected(row.sourceType)}
                    disabledReason={
                        pendingSourceTypes.length > 0 ? 'Finish connecting the sources you picked first' : undefined
                    }
                    aria-label={`Connect ${label}`}
                    data-attr="warehouse-connect-index-checkbox"
                    className="mt-1"
                />
            )}
            <SourceIcon type={row.config.name} size="small" />
            <div className="flex flex-col gap-1 min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                    <span className="font-semibold">{label}</span>
                    {row.connected ? (
                        <LemonTag type="success">Connected</LemonTag>
                    ) : pendingSourceTypes.includes(row.sourceType) ? (
                        <LemonTag type="highlight">Up next</LemonTag>
                    ) : null}
                </div>
                {row.config.caption && (
                    <LemonMarkdown className="text-sm text-secondary" lowKeyHeadings>
                        {row.config.caption}
                    </LemonMarkdown>
                )}
            </div>
        </div>
    )
}
