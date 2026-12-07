import { useEffect, useRef } from 'react'

import { getCookie } from 'lib/api'

import { getHogsV1CommandsUrl, hogsV1Commands } from './generated/api'
import type { HogChatItemKeyApi, HogSnapshotApi } from './generated/api.schemas'

const MARK_INTERVAL_MS = 3000

function markVisited(project: number, hog: string, keepalive = false): void {
    const body = { commands: [{ id: crypto.randomUUID(), topic: hog, command: { kind: 'MarkVisited' as const } }] }
    if (keepalive) {
        void fetch(getHogsV1CommandsUrl(String(project)), {
            method: 'POST',
            keepalive: true,
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCookie('posthog_csrftoken') || '' },
            body: JSON.stringify(body),
        }).catch(() => undefined)
        return
    }
    void hogsV1Commands(String(project), body).catch(() => undefined)
}

export function useVisitMarker(
    project: number,
    hog: string,
    snapshot: HogSnapshotApi | null | undefined,
    latest: string | undefined
): HogChatItemKeyApi | null {
    const visit = useRef<{ hog: string; marker: HogChatItemKeyApi | null }>()
    if (snapshot && visit.current?.hog !== hog) {
        visit.current = { hog, marker: snapshot.first_unseen ?? null }
    }
    const opened = visit.current?.hog === hog
    const schedule = useRef<() => void>()
    useEffect(() => {
        if (!opened) {
            return
        }
        let sentAt = 0
        let timer = 0
        const stop = (): void => {
            window.clearTimeout(timer)
            timer = 0
        }
        const mark = (): void => {
            stop()
            sentAt = Date.now()
            markVisited(project, hog)
        }
        const queue = (): void => {
            if (document.hidden || timer) {
                return
            }
            const wait = sentAt + MARK_INTERVAL_MS - Date.now()
            if (wait <= 0) {
                mark()
            } else {
                timer = window.setTimeout(() => {
                    timer = 0
                    if (!document.hidden) {
                        mark()
                    }
                }, wait)
            }
        }
        const hide = (): void => {
            stop()
            markVisited(project, hog, true)
        }
        const onVisibility = (): void => (document.hidden ? hide() : queue())
        schedule.current = queue
        document.addEventListener('visibilitychange', onVisibility)
        window.addEventListener('pagehide', hide)
        return () => {
            schedule.current = undefined
            document.removeEventListener('visibilitychange', onVisibility)
            window.removeEventListener('pagehide', hide)
            stop()
            if (!document.hidden) {
                markVisited(project, hog)
            }
        }
    }, [project, hog, opened])
    useEffect(() => {
        schedule.current?.()
    }, [latest, opened])
    return opened ? (visit.current?.marker ?? null) : null
}
