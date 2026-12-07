import { useActions, useValues } from 'kea'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'

import { Button } from '@posthog/quill'

import { endPinned } from './chatEnd'
import { HogTurnWork } from './HogTurnWork'
import { hogTurnWorkLogic } from './hogTurnWorkLogic'
import { visibleRows } from './hogTurnWorkUtils'
import { takePlace } from './keepInPlace'
import { emptyWork } from './runLog'

export function HogReplyWork({
    project,
    hog,
    thread,
    run,
    steps,
    seconds,
}: {
    project: number
    hog: string
    thread: string
    run?: string
    steps?: number
    seconds?: number
}): JSX.Element | null {
    const logic = hogTurnWorkLogic({ project, hog, thread, run })
    const {
        loadedTurn: loaded,
        loadedTurnLoading: loading,
        turnResolved,
        cachedTurn: cached,
        settledInCache,
        showRetry,
    } = useValues(logic)
    const { loadTurnWork } = useActions(logic)
    const box = useRef<HTMLDivElement>(null)
    const [near, setNear] = useState(false)
    const known = steps !== undefined
    useEffect(() => {
        const element = box.current
        if (known || near || !element) {
            return
        }
        const observer = new IntersectionObserver(
            (entries) => {
                if (entries.some((entry) => entry.isIntersecting)) {
                    setNear(true)
                }
            },
            { root: element.closest('.quill-chat-message-scroller__viewport'), rootMargin: '100% 0px' }
        )
        observer.observe(element)
        return () => observer.disconnect()
    }, [known, near])
    const shown = known ? steps > 0 : Boolean(turnResolved && loaded && visibleRows(loaded.work).length > 0)
    useLayoutEffect(() => {
        if (shown) {
            takePlace(thread, endPinned() ? null : box.current?.querySelector<HTMLElement>('.HogsWork__summary'))
        }
    }, [shown, thread])
    useEffect(() => {
        if (!known && near && !settledInCache) {
            loadTurnWork()
        }
    }, [known, near, settledInCache, loadTurnWork])
    return (
        <div ref={box} className="HogsReplyWork">
            {shown && (
                <HogTurnWork
                    work={loaded?.work ?? emptyWork()}
                    live={false}
                    startedAt={loaded?.startedAt}
                    finishedAt={loaded?.finishedAt}
                    links={loaded?.links}
                    stopped={loaded?.stopped}
                    failed={loaded?.failed}
                    startOpen={cached?.open}
                    count={steps}
                    seconds={seconds}
                    onRequest={known && !loaded && !loading ? () => loadTurnWork() : undefined}
                />
            )}
            {showRetry && (known || !shown) && (
                <p className="HogsWork__retry" role="alert">
                    Could not load the steps for this reply.
                    <Button size="xs" variant="link-muted" onClick={() => loadTurnWork()}>
                        Retry
                    </Button>
                </p>
            )}
        </div>
    )
}
