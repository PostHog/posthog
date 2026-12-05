import './hogTurnWork.scss'

import { motion } from 'motion/react'
import { useContext, useId, useState } from 'react'

import { Link } from 'lib/lemon-ui/Link'

import { EASE_OUT, ROW_HEIGHT, type Row, firstSentence, format, isRunning, lastSentence } from './hogTurnWorkUtils'
import { HogWorkCollapse } from './HogWorkCollapse'
import { HogWorkReadingContext } from './hogWorkReading'
import { HogWorkStatusIcon } from './HogWorkStatusIcon'

export function HogWorkRow({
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
    const stopped = row.kind === 'step' && row.step.status === 'cancelled'
    const status =
        row.kind === 'thought' ? 'thought' : failed ? 'failed' : stopped ? 'stopped' : running ? 'running' : 'done'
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
                <HogWorkStatusIcon status={status} />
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
                        {stopped && <span className="HogsWork__stopped">Stopped</span>}
                        {row.step.detail && <code className="HogsWork__tool">{row.step.detail}</code>}
                    </>
                )}
            </button>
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
