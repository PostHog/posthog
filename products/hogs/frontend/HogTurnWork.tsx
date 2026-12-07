import './hogTurnWork.scss'

import { MotionConfig } from 'motion/react'
import { useContext, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'

import { IconChevronRight } from '@posthog/icons'

import { leaveEnd } from './chatEnd'
import { firstSentence, formatDuration, isRunning, lastSentence, visibleRows } from './hogTurnWorkUtils'
import { HogWorkCollapse } from './HogWorkCollapse'
import { HogWorkList } from './HogWorkList'
import { HogWorkReadingContext } from './hogWorkReading'
import { HogWorkStatusIcon } from './HogWorkStatusIcon'
import { HogWorkSwap } from './HogWorkSwap'
import { keepInPlace } from './keepInPlace'
import { stoppedWork, type TurnWork } from './runLog'

const NOT_STARTED_AFTER_MS = 2 * 60 * 1000
const CHAT_NOT_STARTED = 'This run has not started yet. It can take a few minutes. You can stop it and send again.'

function useNow(active: boolean): number {
    const [now, setNow] = useState(() => Date.now())
    useEffect(() => {
        if (!active) {
            return
        }
        const timer = window.setInterval(() => setNow(Date.now()), 1000)
        return () => window.clearInterval(timer)
    }, [active])
    return now
}

export function HogTurnWork({
    work,
    live,
    startedAt,
    finishedAt,
    links = {},
    settle = false,
    startOpen = false,
    onSettled,
    onOpenChange,
    status,
    stopped = false,
    failed = false,
    notStartedText = CHAT_NOT_STARTED,
    count,
    seconds,
    onRequest,
}: {
    work: TurnWork
    live: boolean
    startedAt?: string
    finishedAt?: string
    links?: Record<string, string>
    settle?: boolean
    startOpen?: boolean
    onSettled?: () => void
    onOpenChange?: (open: boolean) => void
    status?: string
    stopped?: boolean
    failed?: boolean
    notStartedText?: string
    count?: number
    seconds?: number
    onRequest?: () => void
}): JSX.Element | null {
    const listId = useId()
    const read = useContext(HogWorkReadingContext)
    const [open, setOpen] = useState(startOpen)
    const [settling, setSettling] = useState(settle)
    const summary = useRef<HTMLButtonElement>(null)
    const held = useRef<number>()
    useLayoutEffect(() => {
        keepInPlace(summary.current, held.current)
        held.current = undefined
    }, [open])
    const wasLive = useRef(live)
    const firstRender = useRef(true)
    useEffect(() => {
        firstRender.current = false
    }, [])
    useEffect(() => {
        if (settle) {
            const timer = window.setTimeout(() => {
                setSettling(false)
                setOpen(false)
                onSettled?.()
            }, 16)
            return () => window.clearTimeout(timer)
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [])
    useEffect(() => {
        if (wasLive.current && !live) {
            setOpen(false)
        }
        wasLive.current = live
    }, [live])
    const showLive = live || settling
    const now = useNow(live && Boolean(startedAt))
    const shown = useMemo(() => (stopped && !live ? stoppedWork(work) : work), [stopped, live, work])
    const rows = visibleRows(shown)
    const steps = rows.flatMap((row) => (row.kind === 'step' ? [row.step] : []))
    const runningRow = rows.findLast((row) => row.kind === 'step' && isRunning(row.step))
    const currentRow = live && !open ? (runningRow ?? rows.at(-1)) : undefined
    if (!live && !rows.length && !count) {
        return null
    }
    const started = startedAt ? Date.parse(startedAt) : NaN
    const notStarted = live && !rows.length && Number.isFinite(started) && now - started > NOT_STARTED_AFTER_MS
    if (notStarted) {
        return (
            <div className="HogsWork">
                <p className="HogsWork__notice">
                    <HogWorkStatusIcon status="waiting" />
                    <span>{notStartedText}</span>
                </p>
            </div>
        )
    }
    const ended = live ? now : finishedAt ? Date.parse(finishedAt) : NaN
    const duration =
        !live && seconds !== undefined
            ? formatDuration(seconds * 1000)
            : Number.isFinite(started) && Number.isFinite(ended)
              ? formatDuration(ended - started)
              : ''
    const total = !showLive && count ? count : steps.length
    const headline = showLive
        ? rows.length
            ? 'Working'
            : status || 'Starting'
        : total
          ? `Worked through ${total} ${total === 1 ? 'step' : 'steps'}`
          : 'Thought'
    const currentText = !currentRow
        ? ''
        : currentRow.kind === 'step'
          ? currentRow.step.label
          : currentRow === rows.at(-1)
            ? lastSentence(currentRow.text)
            : firstSentence(currentRow.text)
    const headerStatus = showLive ? 'running' : failed ? 'failed' : stopped ? 'stopped' : 'done'
    const outcomeLabel = { failed: 'Failed', stopped: 'Stopped', running: undefined, done: undefined }[headerStatus]
    return (
        <MotionConfig reducedMotion="user">
            <div className="HogsWork" data-live={showLive || undefined} data-open={open || undefined}>
                <button
                    ref={summary}
                    type="button"
                    className="HogsWork__summary"
                    aria-expanded={open}
                    aria-controls={listId}
                    disabled={!rows.length && !count}
                    onClick={() => {
                        if (!rows.length) {
                            onRequest?.()
                        }
                        leaveEnd()
                        read()
                        held.current = summary.current?.getBoundingClientRect().top
                        setOpen(!open)
                        onOpenChange?.(!open)
                    }}
                >
                    <HogWorkStatusIcon status={headerStatus} />
                    <HogWorkSwap id={headline} className="HogsWork__lead">
                        <span className="HogsWork__headline">{headline}</span>
                        {outcomeLabel && <span className={`HogsWork__${headerStatus}`}>{outcomeLabel}</span>}
                        {duration && <span className="HogsWork__duration">{duration}</span>}
                        {(rows.length > 0 || !!count) && <IconChevronRight className="HogsWork__chevron" aria-hidden />}
                    </HogWorkSwap>
                    {currentRow && !!currentText && (
                        <HogWorkSwap
                            id={currentRow.id}
                            className={
                                currentRow.kind === 'thought'
                                    ? 'HogsWork__current HogsWork__current--thought'
                                    : 'HogsWork__current'
                            }
                        >
                            {currentText}
                        </HogWorkSwap>
                    )}
                </button>
                <HogWorkCollapse open={open && rows.length > 0} id={listId}>
                    <HogWorkList rows={rows} live={live} links={links} animateIn={!firstRender.current} />
                </HogWorkCollapse>
            </div>
        </MotionConfig>
    )
}
