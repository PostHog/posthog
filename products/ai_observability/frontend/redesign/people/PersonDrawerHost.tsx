import { useActions, useValues } from 'kea'
import { useRef } from 'react'

import { Resizer } from 'lib/lemon-ui/Resizer/Resizer'
import { ResizerLogicProps, resizerLogic } from 'lib/lemon-ui/Resizer/resizerLogic'
import { teamLogic } from 'scenes/teamLogic'

import { panelLayoutLogic } from '~/layout/panel-layout/panelLayoutLogic'

import type { TraceListItemApi } from '../../generated/api.schemas'
import { isDetailPanelFullWidth } from '../shared/components/DetailPanel'
import { TraceDrawerHost } from '../trace/TraceDrawerHost'
import { traceDrawerLogic } from '../trace/traceDrawerLogic'
import { TraceDrawerRowsSync } from '../trace/TraceDrawerRowsHost'
import { PersonDrawerBody } from './components/PersonDrawerBody'
import { PERSON_TRACES_LIST, personDrawerLogic } from './personDrawerLogic'

export interface PersonDrawerHostProps {
    personId: string
}

/** The open person's drawer. A recent trace opens in its place, with a way back to the person. */
export function PersonDrawerHost({ personId }: PersonDrawerHostProps): JSX.Element {
    const logic = personDrawerLogic({ personId })
    const {
        person,
        personLoad,
        isNew,
        firstSeen,
        recentTracesLoad,
        recentTraceRows,
        previews,
        recentSessionsLoad,
        sessionTitles,
        sessionHref,
        viewAllHref,
        personHref,
        openTraceId,
    } = useValues(logic)
    const { close, retry } = useActions(logic)
    const { openRow, close: closeTrace } = useActions(traceDrawerLogic({ listId: PERSON_TRACES_LIST }))
    const { timezone } = useValues(teamLogic)
    const { mainContentRect } = useValues(panelLayoutLogic)

    const containerRef = useRef<HTMLDivElement>(null)
    const resizerProps: ResizerLogicProps = {
        containerRef,
        logicKey: 'person-drawer',
        placement: 'left',
        persistent: true,
        minSize: 480,
    }
    const { desiredSize } = useValues(resizerLogic(resizerProps))

    const openTrace = (trace: TraceListItemApi): void => {
        const row = recentTraceRows.find(({ traceId }) => traceId === trace.id)
        if (row) {
            openRow(row)
        }
    }

    return (
        <>
            <TraceDrawerRowsSync listId={PERSON_TRACES_LIST} rows={recentTraceRows} />
            <TraceDrawerHost
                listId={PERSON_TRACES_LIST}
                back={{ label: person?.person.label ?? 'Back to person', onBack: closeTrace }}
            />
            {/* An open trace takes the drawer's place, and closing it shows the person again. */}
            {!openTraceId && mainContentRect ? (
                <PersonDrawerBody
                    rect={mainContentRect}
                    width={desiredSize ?? Math.round((mainContentRect.width * 2) / 3)}
                    containerRef={containerRef}
                    resizer={isDetailPanelFullWidth(mainContentRect.width) ? null : <Resizer {...resizerProps} />}
                    onClose={close}
                    person={person}
                    personLoad={personLoad}
                    isNew={isNew}
                    firstSeen={firstSeen}
                    recentTraces={recentTracesLoad}
                    previews={previews}
                    recentSessions={recentSessionsLoad}
                    sessionTitles={sessionTitles}
                    sessionHref={sessionHref}
                    timezone={timezone}
                    viewAllHref={viewAllHref}
                    personHref={personHref}
                    onRetry={retry}
                    onOpenTrace={openTrace}
                />
            ) : null}
        </>
    )
}
