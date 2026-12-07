import './hogTurnWork.scss'

import { motion } from 'motion/react'
import { useContext, useId, useState } from 'react'

import { Link } from 'lib/lemon-ui/Link'

import { HogButtonCard } from './HogButtonCard'
import { EASE_OUT, type Row, firstSentence, format, isRunning, lastSentence } from './hogTurnWorkUtils'
import { HogWorkCollapse } from './HogWorkCollapse'
import { HogWorkReadingContext } from './hogWorkReading'
import { HogWorkStatusIcon } from './HogWorkStatusIcon'

export function HogWorkRow({
    row,
    live,
    streaming,
    link,
}: {
    row: Row
    live: boolean
    streaming: boolean
    link?: string
}): JSX.Element {
    const [open, setOpen] = useState(false)
    const [truncated, setTruncated] = useState(false)
    const detailId = useId()
    const read = useContext(HogWorkReadingContext)
    const running = row.kind === 'step' && live && isRunning(row.step)
    const failed = row.kind === 'step' && row.step.status === 'failed'
    const stopped = row.kind === 'step' && row.step.status === 'cancelled'
    const status =
        row.kind === 'thought' ? 'thought' : failed ? 'failed' : stopped ? 'stopped' : running ? 'running' : 'done'
    const canOpen =
        row.kind === 'thought' ? !streaming : row.step.input != null || row.step.output != null || Boolean(link)
    const thought = row.kind === 'thought' ? (streaming ? lastSentence(row.text) : firstSentence(row.text)) : ''
    const full =
        row.kind === 'thought' ? thought : row.step.detail ? `${row.step.label} · ${row.step.detail}` : row.step.label
    return (
        <motion.li
            className="HogsWork__item"
            data-open={open || undefined}
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            transition={{ duration: 0.16, ease: EASE_OUT }}
        >
            <HogButtonCard card={full} inactive={!truncated}>
                <button
                    type="button"
                    className="HogsWork__row"
                    data-status={status}
                    data-running={running || streaming || undefined}
                    aria-expanded={canOpen ? open : undefined}
                    aria-controls={canOpen ? detailId : undefined}
                    disabled={!canOpen}
                    onPointerEnter={(event) =>
                        setTruncated(
                            [
                                ...event.currentTarget.querySelectorAll(
                                    '.HogsWork__label, .HogsWork__thought, .HogsWork__tool'
                                ),
                            ].some((part) => part.scrollWidth > part.clientWidth)
                        )
                    }
                    onClick={() => {
                        read()
                        setOpen(!open)
                    }}
                >
                    <HogWorkStatusIcon status={status} />
                    {row.kind === 'thought' ? (
                        <>
                            <span className="HogsWork__label">{streaming ? 'Thinking' : 'Thought'}</span>
                            <span className="HogsWork__thought">{thought}</span>
                        </>
                    ) : (
                        <>
                            <span className="HogsWork__label">{row.step.label}</span>
                            {failed && <span className="HogsWork__failed">Failed</span>}
                            {stopped && <span className="HogsWork__stopped">Stopped</span>}
                            {row.step.detail && <code className="HogsWork__tool">{row.step.detail}</code>}
                        </>
                    )}
                </button>
            </HogButtonCard>
            <HogWorkCollapse open={open} id={detailId}>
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
            </HogWorkCollapse>
        </motion.li>
    )
}
