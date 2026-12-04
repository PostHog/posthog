import './hogTurnWork.scss'

import { AnimatePresence, MotionConfig, motion } from 'motion/react'
import { useContext, useEffect, useId, useRef, useState } from 'react'

import { IconCheck, IconChevronRight, IconLightBulb, IconX } from '@posthog/icons'
import { Spinner } from '@posthog/quill'

import { Link } from 'lib/lemon-ui/Link'

import { HogWorkReadingContext } from './hogWorkReading'
import type { RunStep, TurnWork, WorkItem } from './runLog'

const EASE_OUT = [0.23, 1, 0.32, 1] as const
const EASE_IN_OUT = [0.77, 0, 0.175, 1] as const
export const SETTLE_DELAY_S = 0.35
const ROW_HEIGHT = 28

type Row = { kind: 'thought'; id: string; text: string } | { kind: 'step'; id: string; step: RunStep }

function visibleRows(work: TurnWork): Row[] {
    return work.items.flatMap((item: WorkItem): Row[] => {
        if (item.kind === 'thought') {
            return item.text.trim() ? [item] : []
        }
        const step = work.steps.get(item.id)
        return step && !step.internal ? [{ kind: 'step', id: item.id, step }] : []
    })
}

function isRunning(step: RunStep): boolean {
    return step.status !== 'completed' && step.status !== 'failed'
}

function firstSentence(text: string): string {
    const flat = text.trim().replace(/\s+/g, ' ')
    const end = flat.search(/[.!?](\s|$)/)
    return end > 0 ? flat.slice(0, end + 1) : flat
}

function lastSentence(text: string): string {
    const parts = text
        .trim()
        .replace(/\s+/g, ' ')
        .split(/(?<=[.!?])\s+/)
        .filter(Boolean)
    return parts.at(-1) ?? ''
}

function formatDuration(ms: number): string {
    const seconds = Math.max(0, Math.round(ms / 1000))
    if (seconds < 60) {
        return `${seconds}s`
    }
    const minutes = Math.floor(seconds / 60)
    return seconds % 60 ? `${minutes}m ${seconds % 60}s` : `${minutes}m`
}

function format(value: unknown): string {
    const text = typeof value === 'string' ? value : JSON.stringify(value, null, 2)
    return text.length > 6000 ? text.slice(0, 6000) + '\n…' : text
}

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

function Swap({ id, children, className }: { id: string; children: React.ReactNode; className?: string }): JSX.Element {
    return (
        <span className="HogsWork__swap">
            <AnimatePresence initial={false}>
                <motion.span
                    key={id}
                    className={className}
                    initial={{ opacity: 0, filter: 'blur(2px)' }}
                    animate={{ opacity: 1, filter: 'blur(0px)' }}
                    exit={{ opacity: 0, filter: 'blur(2px)', transition: { duration: 0.14, ease: EASE_OUT } }}
                    transition={{ duration: 0.22, ease: EASE_OUT }}
                >
                    {children}
                </motion.span>
            </AnimatePresence>
        </span>
    )
}

function StatusIcon({ status }: { status: 'running' | 'done' | 'failed' | 'thought' }): JSX.Element {
    return (
        <span className="HogsWork__icon" data-status={status}>
            <AnimatePresence mode="popLayout" initial={false}>
                <motion.span
                    key={status}
                    className="HogsWork__glyph"
                    initial={{ opacity: 0, scale: 0.6 }}
                    animate={{ opacity: 1, scale: 1 }}
                    exit={{ opacity: 0, scale: 0.6, transition: { duration: 0.1 } }}
                    transition={{ duration: 0.18, ease: EASE_OUT }}
                >
                    {status === 'running' ? (
                        <Spinner />
                    ) : status === 'failed' ? (
                        <IconX aria-label="Failed" />
                    ) : status === 'thought' ? (
                        <IconLightBulb aria-hidden />
                    ) : (
                        <IconCheck aria-label="Done" />
                    )}
                </motion.span>
            </AnimatePresence>
        </span>
    )
}

const collapseVariants = {
    open: {
        height: 'auto',
        opacity: 1,
        transition: {
            height: { duration: 0.28, ease: EASE_OUT },
            opacity: { duration: 0.22, delay: 0.04, ease: EASE_OUT },
        },
    },
    closed: (delay: number) => ({
        height: 0,
        opacity: 0,
        transition: {
            height: { duration: 0.32, ease: EASE_IN_OUT, delay },
            opacity: { duration: 0.24, ease: EASE_OUT, delay },
        },
    }),
}

function Collapse({
    open,
    id,
    children,
    delay = 0,
}: {
    open: boolean
    id?: string
    children: React.ReactNode
    delay?: number
}): JSX.Element {
    return (
        <AnimatePresence initial={false} custom={delay}>
            {open && (
                <motion.div
                    id={id}
                    className="HogsWork__collapse"
                    custom={delay}
                    variants={collapseVariants}
                    initial="closed"
                    animate="open"
                    exit="closed"
                >
                    {children}
                </motion.div>
            )}
        </AnimatePresence>
    )
}

function WorkRow({
    row,
    live,
    streaming,
    link,
    index,
    stagger,
}: {
    row: Row
    live: boolean
    streaming: boolean
    link?: string
    index: number
    stagger: boolean
}): JSX.Element {
    const [open, setOpen] = useState(false)
    const detailId = useId()
    const read = useContext(HogWorkReadingContext)
    const running = row.kind === 'step' && live && isRunning(row.step)
    const failed = row.kind === 'step' && row.step.status === 'failed'
    const status = row.kind === 'thought' ? 'thought' : failed ? 'failed' : running ? 'running' : 'done'
    const canOpen =
        row.kind === 'thought' ? !streaming : row.step.input != null || row.step.output != null || Boolean(link)
    return (
        <motion.li
            className="HogsWork__item"
            data-open={open || undefined}
            initial={stagger ? { opacity: 0, y: 4 } : { opacity: 0, height: 0 }}
            animate={
                stagger ? { opacity: 1, y: 0 } : { opacity: 1, height: ROW_HEIGHT, transitionEnd: { height: 'auto' } }
            }
            transition={
                stagger
                    ? { duration: 0.22, ease: EASE_OUT, delay: Math.min(index, 8) * 0.03 }
                    : {
                          height: { duration: 0.24, ease: EASE_OUT },
                          opacity: { duration: 0.2, delay: 0.08, ease: EASE_OUT },
                      }
            }
        >
            <button
                type="button"
                className="HogsWork__row"
                data-status={status}
                data-running={running || streaming || undefined}
                aria-expanded={canOpen ? open : undefined}
                aria-controls={canOpen ? detailId : undefined}
                disabled={!canOpen}
                onClick={() => {
                    read()
                    setOpen(!open)
                }}
            >
                <StatusIcon status={status} />
                {row.kind === 'thought' ? (
                    <>
                        <span className="HogsWork__label">{streaming ? 'Thinking' : 'Thought'}</span>
                        <span className="HogsWork__thought">
                            {streaming ? lastSentence(row.text) : firstSentence(row.text)}
                        </span>
                    </>
                ) : (
                    <>
                        <span className="HogsWork__label">{row.step.label}</span>
                        {failed && <span className="HogsWork__failed">Failed</span>}
                        {row.step.detail && <code className="HogsWork__tool">{row.step.detail}</code>}
                    </>
                )}
            </button>
            <Collapse open={open} id={detailId}>
                <div className="HogsWork__detail">
                    {row.kind === 'thought' ? (
                        <p className="HogsWork__thinking">{row.text.trim()}</p>
                    ) : (
                        <>
                            {link && (
                                <Link className="HogsWork__open" to={link} target="_blank" targetBlankIcon>
                                    Open in PostHog
                                </Link>
                            )}
                            {row.step.input != null && (
                                <>
                                    <p className="HogsWork__caption">Input</p>
                                    <pre>{format(row.step.input)}</pre>
                                </>
                            )}
                            {row.step.output != null && (
                                <>
                                    <p className="HogsWork__caption">{failed ? 'Error' : 'Result'}</p>
                                    <pre data-failed={failed || undefined}>{format(row.step.output)}</pre>
                                </>
                            )}
                        </>
                    )}
                </div>
            </Collapse>
        </motion.li>
    )
}

function WorkList({
    rows,
    live,
    links,
    animateIn,
}: {
    rows: Row[]
    live: boolean
    links: Record<string, string>
    animateIn: boolean
}): JSX.Element {
    const first = useRef(true)
    useEffect(() => {
        first.current = false
    }, [])
    const lastThought = live && rows.at(-1)?.kind === 'thought' ? rows.at(-1)?.id : undefined
    return (
        <ol className="HogsWork__list">
            <AnimatePresence initial={animateIn}>
                {rows.map((row, index) => (
                    <WorkRow
                        key={row.id}
                        row={row}
                        live={live}
                        streaming={row.id === lastThought}
                        link={links[row.id]}
                        index={index}
                        stagger={first.current}
                    />
                ))}
            </AnimatePresence>
        </ol>
    )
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
}): JSX.Element | null {
    const listId = useId()
    const read = useContext(HogWorkReadingContext)
    const [open, setOpen] = useState(startOpen)
    const [autoClosing, setAutoClosing] = useState(false)
    const [settling, setSettling] = useState(settle)
    const wasLive = useRef(live)
    const firstRender = useRef(true)
    useEffect(() => {
        firstRender.current = false
    }, [])
    useEffect(() => {
        if (settle) {
            const timer = window.setTimeout(() => {
                setSettling(false)
                setAutoClosing(true)
                setOpen(false)
                onSettled?.()
            }, 16)
            return () => window.clearTimeout(timer)
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [])
    useEffect(() => {
        if (wasLive.current && !live) {
            setAutoClosing(true)
            setOpen(false)
        }
        wasLive.current = live
    }, [live])
    const showLive = live || settling
    const now = useNow(live && Boolean(startedAt))
    const rows = visibleRows(work)
    const steps = rows.flatMap((row) => (row.kind === 'step' ? [row.step] : []))
    const failed = steps.filter((step) => step.status === 'failed').length
    const runningRow = rows.findLast((row) => row.kind === 'step' && isRunning(row.step))
    const currentRow = live && !open ? (runningRow ?? rows.at(-1)) : undefined
    if (!live && !rows.length) {
        return null
    }
    const started = startedAt ? Date.parse(startedAt) : NaN
    const ended = live ? now : finishedAt ? Date.parse(finishedAt) : NaN
    const duration = Number.isFinite(started) && Number.isFinite(ended) ? formatDuration(ended - started) : ''
    const headline = showLive
        ? rows.length
            ? 'Working'
            : status || 'Starting'
        : steps.length
          ? `Worked through ${steps.length} ${steps.length === 1 ? 'step' : 'steps'}`
          : 'Thought'
    const currentText = !currentRow
        ? ''
        : currentRow.kind === 'step'
          ? currentRow.step.label
          : currentRow === rows.at(-1)
            ? lastSentence(currentRow.text)
            : firstSentence(currentRow.text)
    const headerStatus = showLive ? 'running' : failed ? 'failed' : 'done'
    return (
        <MotionConfig reducedMotion="user">
            <div className="HogsWork" data-live={showLive || undefined} data-open={open || undefined}>
                <button
                    type="button"
                    className="HogsWork__summary"
                    aria-expanded={open}
                    aria-controls={listId}
                    disabled={!rows.length}
                    onClick={() => {
                        read()
                        setAutoClosing(false)
                        setOpen(!open)
                        onOpenChange?.(!open)
                    }}
                >
                    <StatusIcon status={headerStatus} />
                    <Swap id={headline} className="HogsWork__lead">
                        <span className="HogsWork__headline">{headline}</span>
                        {failed > 0 && !showLive && <span className="HogsWork__failed">{failed} failed</span>}
                        {duration && <span className="HogsWork__duration">{duration}</span>}
                        {rows.length > 0 && <IconChevronRight className="HogsWork__chevron" aria-hidden />}
                    </Swap>
                    {currentRow && currentText && (
                        <Swap
                            id={currentRow.id}
                            className={
                                currentRow.kind === 'thought'
                                    ? 'HogsWork__current HogsWork__current--thought'
                                    : 'HogsWork__current'
                            }
                        >
                            {currentText}
                        </Swap>
                    )}
                </button>
                <Collapse open={open && rows.length > 0} id={listId} delay={autoClosing ? SETTLE_DELAY_S : 0}>
                    <WorkList rows={rows} live={live} links={links} animateIn={!firstRender.current} />
                </Collapse>
            </div>
        </MotionConfig>
    )
}
