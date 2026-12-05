import { useActions, useValues } from 'kea'
import { useEffect, useRef, useState } from 'react'

import { Button } from '@posthog/quill'

import { HogTurnWork } from './HogTurnWork'
import { hogTurnWorkLogic } from './hogTurnWorkLogic'

function useNearViewport(): [React.RefObject<HTMLDivElement>, boolean] {
    const ref = useRef<HTMLDivElement>(null)
    const [near, setNear] = useState(false)
    useEffect(() => {
        const element = ref.current
        if (!element || near) {
            return
        }
        const observer = new IntersectionObserver((entries) => entries.some((e) => e.isIntersecting) && setNear(true), {
            rootMargin: '600px 0px',
        })
        observer.observe(element)
        return () => observer.disconnect()
    }, [near])
    return [ref, near]
}

export function HogReplyWork({
    project,
    hog,
    thread,
    run,
}: {
    project: number
    hog: string
    thread: string
    run?: string
}): JSX.Element {
    const logic = hogTurnWorkLogic({ project, hog, thread, run })
    const { loadedTurn: loaded, turnResolved, cachedTurn: cached, settledInCache, showRetry } = useValues(logic)
    const { loadTurnWork, settleTurn } = useActions(logic)
    const [ref, near] = useNearViewport()
    const wanted = !settledInCache && (near || !!cached)
    useEffect(() => {
        if (wanted) {
            loadTurnWork()
        }
    }, [wanted, loadTurnWork])
    return (
        <div ref={ref} className="HogsReplyWork">
            {!turnResolved ? (
                <div className="HogsWork__placeholder" aria-hidden />
            ) : loaded ? (
                <HogTurnWork
                    work={loaded.work}
                    live={false}
                    startedAt={loaded.startedAt}
                    finishedAt={loaded.finishedAt}
                    links={loaded.links}
                    stopped={loaded.stopped}
                    failed={loaded.failed}
                    settle={cached?.settle}
                    startOpen={Boolean(cached?.settle && cached.open)}
                    onSettled={settleTurn}
                />
            ) : showRetry ? (
                <p className="HogsWork__retry" role="alert">
                    Could not load the steps for this reply.
                    <Button size="xs" variant="link-muted" onClick={() => loadTurnWork()}>
                        Retry
                    </Button>
                </p>
            ) : null}
        </div>
    )
}
