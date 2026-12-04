import { useEffect, useRef, useState } from 'react'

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

export function HogReplyWork({ project, hog, thread }: { project: number; hog: string; thread: string }): JSX.Element {
    const [cached] = useState(() => peekTurn(thread))
    const [loaded, setLoaded] = useState<LoadedTurn | null | undefined>(
        cached
            ? {
                  work: cached.work,
                  startedAt: cached.startedAt,
                  finishedAt: cached.finishedAt ?? (cached.settle ? new Date().toISOString() : undefined),
                  links: {},
              }
            : undefined
    )
    const [ref, near] = useNearViewport()
    useEffect(() => {
        if (!near && !cached) {
            return
        }
        const controller = new AbortController()
        chatRunBinding(project, hog, thread, controller.signal).then(
            (binding) => {
                if (controller.signal.aborted) {
                    return
                }
                if (!binding) {
                    setLoaded((previous) => previous ?? null)
                    return
                }
                const attempts = binding.attempts.filter((attempt) => attempt.logs)
                const turn = {
                    work: mergeWork(attempts.map((attempt) => readRunWork(attempt.logs!))),
                    startedAt: binding.attempts[0]?.started_at ?? undefined,
                    finishedAt: binding.attempts.at(-1)?.finished_at ?? undefined,
                }
                rememberTurn(thread, turn)
                setLoaded((previous) => ({
                    ...turn,
                    ...(cached?.settle && previous
                        ? { startedAt: previous.startedAt, finishedAt: previous.finishedAt }
                        : {}),
                    links: Object.fromEntries(
                        attempts.flatMap((attempt) => chatToolResults(attempt.logs!)).map((link) => [link.id, link.url])
                    ),
                }))
            },
            () => setLoaded((previous) => previous ?? null)
        )
        return () => controller.abort()
    }, [near, cached, project, hog, thread])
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
                    settle={cached?.settle}
                    startOpen={Boolean(cached?.settle && cached.open)}
                    onSettled={() => markTurnSettled(thread)}
                />
            ) : null}
        </div>
    )
}
