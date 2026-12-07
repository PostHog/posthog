import { useActions, useValues } from 'kea'
import { useRef } from 'react'

import { Resizer } from 'lib/lemon-ui/Resizer/Resizer'
import { resizerLogic } from 'lib/lemon-ui/Resizer/resizerLogic'
import { teamLogic } from 'scenes/teamLogic'

import { panelLayoutLogic } from '~/layout/panel-layout/panelLayoutLogic'

import type { TraceListItemApi } from '../../generated/api.schemas'
import { diagnosticsDrawerLogic } from '../diagnostics/diagnosticsDrawerLogic'
import { isDetailPanelFullWidth } from '../shared/components/DetailPanel'
import { swappingDrawerResizerProps } from '../shared/swappingDrawerResizer'
import { TraceDrawerHost } from '../trace/TraceDrawerHost'
import { TraceDrawerListId } from '../trace/traceDrawerLists'
import { traceDrawerLogic } from '../trace/traceDrawerLogic'
import { TraceDrawerRowsSync } from '../trace/TraceDrawerRowsHost'
import { ErrorDrawerBody } from './components/ErrorDrawerBody'
import { errorDrawerLogic } from './errorDrawerLogic'

const LIST_ID: TraceDrawerListId = 'error-traces'

export function ErrorDrawerHost(): JSX.Element {
    const drawer = diagnosticsDrawerLogic({ kind: 'error' })
    const { openKey, detailLoad } = useValues(drawer)
    const { close, retry } = useActions(drawer)
    const { errorItem, openMessage, isNew, recentTracesLoad, recentTraceRows, previews, viewAllHref } =
        useValues(errorDrawerLogic)
    const { openTraceId } = useValues(traceDrawerLogic({ listId: LIST_ID }))
    const { openRow, close: closeTrace } = useActions(traceDrawerLogic({ listId: LIST_ID }))
    const { timezone } = useValues(teamLogic)
    const { mainContentRect } = useValues(panelLayoutLogic)

    const containerRef = useRef<HTMLDivElement>(null)
    const resizerProps = swappingDrawerResizerProps(containerRef)
    const { desiredSize } = useValues(resizerLogic(resizerProps))

    const openTrace = (trace: TraceListItemApi): void => {
        const row = recentTraceRows.find(({ traceId }) => traceId === trace.id)
        if (row) {
            openRow(row)
        }
    }

    return (
        <>
            <TraceDrawerRowsSync listId={LIST_ID} rows={recentTraceRows} />
            <TraceDrawerHost
                listId={LIST_ID}
                back={openMessage ? { label: openMessage, onBack: closeTrace } : undefined}
                swapContainerRef={containerRef}
            />
            {/* An open trace takes the drawer's place, and closing it shows the error again. */}
            {openKey && !openTraceId && mainContentRect ? (
                <ErrorDrawerBody
                    rect={mainContentRect}
                    width={desiredSize ?? Math.round((mainContentRect.width * 2) / 3)}
                    containerRef={containerRef}
                    resizer={isDetailPanelFullWidth(mainContentRect.width) ? null : <Resizer {...resizerProps} />}
                    onClose={close}
                    message={openMessage}
                    item={errorItem}
                    isNew={isNew}
                    detail={detailLoad}
                    recentTraces={recentTracesLoad}
                    previews={previews}
                    timezone={timezone}
                    viewAllHref={viewAllHref}
                    onRetry={retry}
                    onOpenTrace={openTrace}
                />
            ) : null}
        </>
    )
}
