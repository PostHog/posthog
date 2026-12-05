import { useEffect, useRef, useState } from 'react'

import { Button } from '@posthog/quill'

import { chatRunBinding } from './chatRunBinding'
import { chatToolResults } from './chatToolResults'
import { HogTurnWork } from './HogTurnWork'
import { emptyWork, readRunWork, type TurnWork } from './runLog'
import { type CachedTurn, markTurnSettled, peekTurn, rememberTurn } from './turnWorkCache'

interface LoadedTurn extends Omit<CachedTurn, 'settle'> {
    links: Record<string, string>
}

function mergeWork(parts: TurnWork[]): TurnWork {
    return parts.reduce(
        (all, part, index) => ({
            items: [
                ...all.items,
                ...part.items.map((item) =>
                    item.kind === 'thought' && index > 0 ? { ...item, id: `${index}-${item.id}` } : item
                ),
            ],
            steps: new Map([...all.steps, ...part.steps]),
        }),
        emptyWork()
    )
}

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
    const key = run ?? thread
    const [cached] = useState(() => peekTurn(key))
    const [loaded, setLoaded] = useState<LoadedTurn | null | undefined>(
        cached
            ? {
                  work: cached.work,
                  startedAt: cached.startedAt,
                  finishedAt: cached.finishedAt ?? (cached.settle ? new Date().toISOString() : undefined),
                  links: cached.links ?? {},
                  stopped: cached.stopped,
                  failed: cached.failed,
              }
            : undefined
    )
    const [ref, near] = useNearViewport()
    const [failed, setFailed] = useState(false)
    const [attempt, setAttempt] = useState(0)
    const settledInCache = Boolean(cached && !cached.settle && cached.links && cached.finishedAt)
    useEffect(() => {
        if (settledInCache || (!near && !cached)) {
            return
        }
        const controller = new AbortController()
        chatRunBinding(project, hog, thread, controller.signal).then(
            (binding) => {
                if (controller.signal.aborted) {
                    return
                }
                const own = run ? binding?.attempts.filter((attempt) => attempt.id === run) : binding?.attempts
                if (!own?.length) {
                    setLoaded((previous) => previous ?? null)
                    return
                }
                const attempts = own.filter((attempt) => attempt.logs)
                const last = own.at(-1)
                const turn = {
                    work: mergeWork(attempts.map((attempt) => readRunWork(attempt.logs!))),
                    startedAt: own[0].started_at ?? undefined,
                    finishedAt: last?.finished_at ?? undefined,
                    stopped: last?.status === 'cancelled',
                    failed: last?.status === 'failed',
                    links: Object.fromEntries(
                        attempts.flatMap((attempt) => chatToolResults(attempt.logs!)).map((link) => [link.id, link.url])
                    ),
                }
                rememberTurn(key, turn)
                setFailed(false)
                setLoaded((previous) => ({
                    ...turn,
                    ...(cached?.settle && previous
                        ? { startedAt: previous.startedAt, finishedAt: previous.finishedAt }
                        : {}),
                }))
            },
            () => {
                if (!controller.signal.aborted) {
                    setFailed(true)
                    setLoaded((previous) => previous ?? null)
                }
            }
        )
        return () => controller.abort()
    }, [settledInCache, near, cached, project, hog, thread, run, key, attempt])
    const showRetry = failed && !loaded
    return (
        <div ref={ref} className="HogsReplyWork">
            {loaded === undefined ? (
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
                    onSettled={() => markTurnSettled(key)}
                />
            ) : showRetry ? (
                <p className="HogsWork__retry" role="alert">
                    Could not load the steps for this reply.
                    <Button
                        size="xs"
                        variant="link-muted"
                        onClick={() => {
                            setFailed(false)
                            setAttempt((count) => count + 1)
                        }}
                    >
                        Retry
                    </Button>
                </p>
            ) : null}
        </div>
    )
}
