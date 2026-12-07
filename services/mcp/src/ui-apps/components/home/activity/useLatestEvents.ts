import { useCallback, useEffect, useRef, useState } from 'react'

import type { HomeEvent } from '../../../apps/home-data'
import { callHomeData, type HomeDataCaller } from '../home-data-client'
import { eventPollDelay, mergeEvents, nextQuietPolls, QUIET_POLL_MS, revisionMoved } from './activity-feed'

export type LatestEventsStatus = 'loading' | 'live' | 'paused' | 'error' | 'unsupported'

export interface LatestEvents {
    // Newest first.
    events: HomeEvent[]
    // Rows that arrived in the latest poll, so they can animate in.
    newIds: ReadonlySet<string>
    status: LatestEventsStatus
    url: string | null
    // The first event that arrived while the page was listening.
    firstEvent: HomeEvent | null
    pause: () => void
    resume: () => void
}

export interface LatestEventsOptions {
    enabled: boolean
    listening: boolean
    onFirstEvent?: (event: HomeEvent) => void
    onRevisionChange?: () => void
}

const NO_IDS: ReadonlySet<string> = new Set()

function documentVisible(): boolean {
    return typeof document === 'undefined' || document.visibilityState !== 'hidden'
}

export function useLatestEvents(
    app: HomeDataCaller | null,
    projectId: number,
    { enabled, listening, onFirstEvent, onRevisionChange }: LatestEventsOptions
): LatestEvents {
    const [events, setEvents] = useState<HomeEvent[]>([])
    const [newIds, setNewIds] = useState<ReadonlySet<string>>(NO_IDS)
    const [url, setUrl] = useState<string | null>(null)
    const [loaded, setLoaded] = useState(false)
    const [failed, setFailed] = useState(false)
    const [unsupported, setUnsupported] = useState(false)
    const [paused, setPaused] = useState(false)
    const [visible, setVisible] = useState(documentVisible)
    const [firstEvent, setFirstEvent] = useState<HomeEvent | null>(null)

    const eventsRef = useRef<HomeEvent[]>([])
    const loadedRef = useRef(false)
    const quietPollsRef = useRef(0)
    const firstEventSeenRef = useRef(false)
    const listeningRef = useRef(listening)
    const onFirstEventRef = useRef(onFirstEvent)
    const onRevisionChangeRef = useRef(onRevisionChange)
    const revisionRef = useRef<number | null>(null)

    useEffect(() => {
        listeningRef.current = listening
        onFirstEventRef.current = onFirstEvent
        onRevisionChangeRef.current = onRevisionChange
    })

    useEffect(() => {
        eventsRef.current = []
        loadedRef.current = false
        quietPollsRef.current = 0
        firstEventSeenRef.current = false
        revisionRef.current = null
        setEvents([])
        setNewIds(NO_IDS)
        setUrl(null)
        setLoaded(false)
        setFailed(false)
        setFirstEvent(null)
    }, [projectId])

    useEffect(() => {
        const onVisibilityChange = (): void => setVisible(documentVisible())
        document.addEventListener('visibilitychange', onVisibilityChange)
        return () => document.removeEventListener('visibilitychange', onVisibilityChange)
    }, [])

    useEffect(() => {
        if (!app || !enabled || paused || !visible || unsupported) {
            return
        }
        const controller = new AbortController()
        let timer: ReturnType<typeof setTimeout> | undefined

        const poll = async (): Promise<void> => {
            const after = eventsRef.current[0]?.timestamp ?? null
            const answer = await callHomeData(app, { part: 'events', project_id: projectId, after }, controller.signal)
            if (controller.signal.aborted) {
                return
            }
            if (answer.state === 'error') {
                if (answer.unsupported) {
                    setUnsupported(true)
                    return
                }
                setFailed(true)
                timer = setTimeout(poll, QUIET_POLL_MS)
                return
            }
            if (revisionMoved(revisionRef.current, answer.rev)) {
                onRevisionChangeRef.current?.()
            }
            revisionRef.current = answer.rev
            const { events: merged, added } = mergeEvents(eventsRef.current, answer.events)
            const listeningNow = listeningRef.current
            const animate = loadedRef.current || listeningNow
            eventsRef.current = merged
            loadedRef.current = true
            quietPollsRef.current = nextQuietPolls(quietPollsRef.current, added.length)
            setEvents(merged)
            setNewIds(animate && added.length ? new Set(added) : NO_IDS)
            setUrl(answer.url)
            setLoaded(true)
            setFailed(false)
            if (listeningNow && added.length && !firstEventSeenRef.current) {
                firstEventSeenRef.current = true
                const arrivals = merged.filter((event) => added.includes(event.uuid))
                const first = arrivals[arrivals.length - 1]
                if (first) {
                    setFirstEvent(first)
                    onFirstEventRef.current?.(first)
                }
            }
            timer = setTimeout(poll, eventPollDelay(quietPollsRef.current, listeningNow))
        }

        void poll()
        return () => {
            controller.abort()
            clearTimeout(timer)
        }
    }, [app, projectId, enabled, paused, visible, unsupported])

    const pause = useCallback(() => setPaused(true), [])
    const resume = useCallback(() => setPaused(false), [])

    const status: LatestEventsStatus = unsupported
        ? 'unsupported'
        : paused
          ? 'paused'
          : failed
            ? 'error'
            : loaded
              ? 'live'
              : 'loading'

    return { events, newIds, status, url, firstEvent, pause, resume }
}
