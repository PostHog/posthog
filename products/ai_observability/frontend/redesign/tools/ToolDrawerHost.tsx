import { useActions, useValues } from 'kea'
import { useRef } from 'react'

import { Resizer } from 'lib/lemon-ui/Resizer/Resizer'
import { resizerLogic } from 'lib/lemon-ui/Resizer/resizerLogic'
import { teamLogic } from 'scenes/teamLogic'

import { panelLayoutLogic } from '~/layout/panel-layout/panelLayoutLogic'

import type { TraceListItemApi } from '../../generated/api.schemas'
import { diagnosticsDrawerLogic } from '../diagnostics/diagnosticsDrawerLogic'
import { isDetailPanelFullWidth } from '../shared/components/DetailPanel'
import { traceRowOf } from '../shared/drawerReads'
import { swappingDrawerResizerProps } from '../shared/swappingDrawerResizer'
import { TraceDrawerHost } from '../trace/TraceDrawerHost'
import { TraceDrawerListId } from '../trace/traceDrawerLists'
import { traceDrawerLogic } from '../trace/traceDrawerLogic'
import { TraceDrawerRowsSync } from '../trace/TraceDrawerRowsHost'
import { ToolDrawerBody } from './components/ToolDrawerBody'
import { ToolTraceSection, toolDrawerLogic } from './toolDrawerLogic'
import { toolTraceMomentLoad } from './toolTraceMoment'

const LIST_ID: TraceDrawerListId = 'tool-traces'

export function ToolDrawerHost(): JSX.Element {
    const drawer = diagnosticsDrawerLogic({ kind: 'tool' })
    const { openKey, detailLoad } = useValues(drawer)
    const { close, retry } = useActions(drawer)
    const {
        toolItem,
        openName,
        showsFailures,
        recentFailuresLoad,
        recentCallsLoad,
        traceRows,
        previews,
        traceCalls,
        viewAllHref,
    } = useValues(toolDrawerLogic)
    const { setTraceSection } = useActions(toolDrawerLogic)
    const { openTraceId } = useValues(traceDrawerLogic({ listId: LIST_ID }))
    const { openRow, close: closeTrace } = useActions(traceDrawerLogic({ listId: LIST_ID }))
    const { timezone } = useValues(teamLogic)
    const { mainContentRect } = useValues(panelLayoutLogic)

    const containerRef = useRef<HTMLDivElement>(null)
    const resizerProps = swappingDrawerResizerProps(containerRef)
    const { desiredSize } = useValues(resizerLogic(resizerProps))

    // The trace drawer steps through the section the trace opened from, which the rows sync hands it.
    const openTrace = (section: ToolTraceSection, trace: TraceListItemApi): void => {
        setTraceSection(section)
        openRow(traceRowOf(trace))
    }

    return (
        <>
            <TraceDrawerRowsSync listId={LIST_ID} rows={traceRows} />
            <TraceDrawerHost
                listId={LIST_ID}
                back={openName ? { label: openName, onBack: closeTrace } : undefined}
                swapContainerRef={containerRef}
            />
            {/* An open trace takes the drawer's place, and closing it shows the tool again. */}
            {openKey && !openTraceId && mainContentRect ? (
                <ToolDrawerBody
                    rect={mainContentRect}
                    width={desiredSize ?? Math.round((mainContentRect.width * 2) / 3)}
                    containerRef={containerRef}
                    resizer={isDetailPanelFullWidth(mainContentRect.width) ? null : <Resizer {...resizerProps} />}
                    onClose={close}
                    name={openName}
                    item={toolItem}
                    detail={detailLoad}
                    showsFailures={showsFailures}
                    recentFailures={recentFailuresLoad}
                    recentCalls={recentCallsLoad}
                    previews={previews}
                    momentOf={(section, trace) => toolTraceMomentLoad(traceCalls, trace.id, section)}
                    timezone={timezone}
                    viewAllHref={viewAllHref}
                    onRetry={retry}
                    onOpenTrace={openTrace}
                />
            ) : null}
        </>
    )
}
