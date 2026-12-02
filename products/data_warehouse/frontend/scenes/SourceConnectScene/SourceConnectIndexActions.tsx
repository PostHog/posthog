import { useActions, useValues } from 'kea'

import { LemonButton } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import { sourceConnectIndexLogic } from './sourceConnectIndexLogic'

export function SourceConnectIndexActions(): JSX.Element {
    const { selectedSourceTypes, creatingSourceType, nextRow, startDisabledReason } = useValues(sourceConnectIndexLogic)
    const { startConnecting, connectNext, stopConnecting } = useActions(sourceConnectIndexLogic)

    if (nextRow) {
        return (
            <div className="flex flex-wrap items-center gap-2">
                <LemonButton
                    type="primary"
                    onClick={connectNext}
                    disabledReason={creatingSourceType ? 'Creating the last source…' : undefined}
                    data-attr="warehouse-connect-index-next"
                >
                    Connect {nextRow.label}
                </LemonButton>
                <LemonButton type="secondary" onClick={stopConnecting} data-attr="warehouse-connect-index-stop">
                    Skip the rest
                </LemonButton>
            </div>
        )
    }

    const count = selectedSourceTypes.length
    return (
        <div className="flex flex-wrap items-center gap-2">
            <LemonButton
                type="primary"
                onClick={() => startConnecting(selectedSourceTypes)}
                disabledReason={startDisabledReason}
                data-attr="warehouse-connect-index-start"
            >
                {count > 1 ? `Connect ${count} sources` : 'Connect source'}
            </LemonButton>
            <LemonButton type="tertiary" to={urls.dataWarehouseSourceNew()} data-attr="warehouse-connect-index-browse">
                Browse all sources
            </LemonButton>
        </div>
    )
}
