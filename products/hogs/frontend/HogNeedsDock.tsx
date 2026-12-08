import './hogNeedsDock.scss'

import { router } from 'kea-router'
import { type ReactNode, useEffect, useLayoutEffect, useRef, useState } from 'react'

import { IconArrowUpRight, IconMinus, IconX } from '@posthog/icons'
import { Button, useChatMessageScroller } from '@posthog/quill'

import { holdEnd } from './chatEnd'
import { HogDotsSpinner } from './HogDotsSpinner'
import { HogTime } from './HogTime'
import { useSteadyDock } from './useSteadyDock'

const SWAP_GUARD_MS = 400

export interface HogDockRequest {
    id: string
    row?: string
    kind: string
    openedAt: string
    card: ReactNode
}

export interface HogDockNotice {
    status: string
    title: string
    reason: string
}

export interface HogDockClosed {
    status: string
    id: string
    kind: string
    title: string
    reason: string
}

function waitingAfter(count: number): string {
    return count > 1 ? `${count - 1} more after this` : ''
}

function prefersStill(): boolean {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches
}

function useSettling(active: boolean): boolean {
    const [settling, setSettling] = useState(active)
    useEffect(() => {
        if (!settling) {
            return
        }
        const timer = window.setTimeout(() => setSettling(false), SWAP_GUARD_MS)
        return () => window.clearTimeout(timer)
    }, [settling])
    return settling
}

function HogNeedsDockCard({
    request,
    rest,
    guarded,
}: {
    request: HogDockRequest
    rest: string
    guarded: boolean
}): JSX.Element {
    const settling = useSettling(guarded)
    const { scrollToMessage } = useChatMessageScroller()
    const row = request.row
    const show = (): void => {
        if (!row) {
            return
        }
        scrollToMessage(row, { align: 'center', behavior: prefersStill() ? 'auto' : 'smooth' })
        const { pathname } = router.values.location
        router.actions.replace(pathname, { ...router.values.searchParams, item: row })
    }
    return (
        <div className="HogsDock__card" data-settling={settling || undefined} data-attr="hogs-dock-card">
            <div className="HogsDock__eyebrow">
                <span className="HogsDock__dot" aria-hidden />
                <span>{request.kind}</span>
                <span aria-hidden>·</span>
                <HogTime time={request.openedAt} />
                <span className="HogsDock__meta">
                    {rest && <span className="HogsDock__rest">{rest}</span>}
                    {row && (
                        <Button
                            size="xs"
                            variant="link-muted"
                            className="HogsDock__show"
                            data-attr="hogs-dock-show-in-chat"
                            onClick={show}
                        >
                            Show in chat
                            <IconArrowUpRight aria-hidden className="HogsDock__showIcon" />
                        </Button>
                    )}
                </span>
            </div>
            <div className="HogsDock__body">{request.card}</div>
        </div>
    )
}

function HogNeedsDockClosed({ closed, onOk }: { closed: HogDockClosed; onOk: () => void }): JSX.Element {
    return (
        <div className="HogsDock__card" role="status" data-attr="hogs-dock-closed">
            <div className="HogsDock__eyebrow">
                <IconMinus aria-hidden className="HogsDock__noticeIcon" />
                <span>{closed.kind}</span>
                <span aria-hidden>·</span>
                <span className="HogsDock__closedTitle">{closed.title}</span>
            </div>
            <div className="HogsDock__body">
                <p className="HogsDock__closedHeading">This request is closed</p>
                <p className="HogsDock__closedDetail">
                    {closed.status} · {closed.reason}. Your answer was not used.
                </p>
                <div className="HogsDock__closedActions">
                    <Button size="sm" variant="outline" data-attr="hogs-dock-closed-ok" onClick={onOk}>
                        OK
                    </Button>
                </div>
            </div>
        </div>
    )
}

export function HogNeedsDock({
    requests,
    holding,
    closed,
    noticeFor,
    onClosedOk,
}: {
    requests: HogDockRequest[]
    holding: boolean
    closed?: HogDockClosed
    noticeFor: (id: string) => HogDockNotice | undefined
    onClosedOk: () => void
}): JSX.Element {
    const steady = useSteadyDock()
    const [notice, setNotice] = useState<HogDockNotice>()
    const visible = requests[0]
    const showHold = !closed && holding && requests.length > 0
    const showCard = !closed && !showHold && !!visible
    const shownId = showCard ? visible.id : undefined
    const previous = useRef<string>()
    const seenClosed = useRef(new Set<string>())
    if (closed) {
        seenClosed.current.add(closed.id)
    }
    const guarded = !!previous.current && previous.current !== shownId
    const layout = JSON.stringify([shownId, showHold, closed?.id ?? null, notice?.title ?? null])
    useLayoutEffect(() => {
        holdEnd()
    }, [layout])
    const ids = requests.map((request) => request.id).join(' ')
    useEffect(() => {
        const gone = previous.current
        const leftQueue = !!gone && !ids.split(' ').includes(gone)
        if (leftQueue && !seenClosed.current.has(gone)) {
            const closing = noticeFor(gone)
            if (closing) {
                setNotice(closing)
            }
        }
        previous.current = shownId
    }, [shownId, ids, closed?.id, noticeFor])
    useEffect(() => {
        if (!notice) {
            return
        }
        const clear = (event: PointerEvent): void => {
            if (!(event.target as HTMLElement).closest('.HogsDock__notice')) {
                setNotice(undefined)
            }
        }
        document.addEventListener('pointerdown', clear, true)
        return () => document.removeEventListener('pointerdown', clear, true)
    }, [notice])
    return (
        <div ref={steady} className="HogsDock" aria-label="Needs you">
            {notice && (
                <p className="HogsDock__notice" role="status" data-attr="hogs-dock-notice">
                    <IconMinus aria-hidden className="HogsDock__noticeIcon" />
                    <span className="HogsDock__noticeText">
                        <strong>{notice.status}</strong> · {notice.title} · {notice.reason}
                    </span>
                    <Button
                        size="icon-sm"
                        variant="link-muted"
                        aria-label="Dismiss"
                        onClick={() => setNotice(undefined)}
                    >
                        <IconX />
                    </Button>
                </p>
            )}
            {closed && <HogNeedsDockClosed closed={closed} onOk={onClosedOk} />}
            {showHold && (
                <p className="HogsDock__hold" role="status" data-attr="hogs-dock-hold">
                    <HogDotsSpinner />
                    <span>The next request comes after this step</span>
                </p>
            )}
            {showCard && (
                <HogNeedsDockCard
                    key={visible.id}
                    request={visible}
                    rest={waitingAfter(requests.length)}
                    guarded={guarded}
                />
            )}
        </div>
    )
}
