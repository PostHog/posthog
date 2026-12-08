import { useValues } from 'kea'

import { IconInfo } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'

import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import { getLoadPreviewSummary } from '~/queries/nodes/DataNode/loadPreviewSummary'

export function QuillOutputSummary({
    localResponse,
}: {
    localResponse?: Record<string, any> | null
}): JSX.Element | null {
    const { response: dataNodeResponse, hasMoreData, dataLimit, responseLoading } = useValues(dataNodeLogic)

    if (responseLoading) {
        return null
    }

    const { rowCountLabel, showRowLimitHint, lastRefreshTimeUtc } = getLoadPreviewSummary(
        dataNodeResponse ?? localResponse,
        hasMoreData,
        dataLimit
    )

    return (
        <div className="flex min-w-0 items-center gap-2">
            <span className="flex items-center gap-1">
                <span translate="no">{rowCountLabel}</span>
                {showRowLimitHint ? (
                    <Button
                        size="icon-sm"
                        tooltip="Add a LIMIT clause to return more rows."
                        aria-label="Row limit information"
                        data-attr="sql-editor-row-limit"
                    >
                        <IconInfo />
                    </Button>
                ) : null}
            </span>
            {lastRefreshTimeUtc ? (
                <>
                    <span aria-hidden="true">·</span>
                    <span>
                        <TZLabel noStyles time={lastRefreshTimeUtc} />
                    </span>
                </>
            ) : null}
        </div>
    )
}
