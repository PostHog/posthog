import './hogTurnWork.scss'

import { AnimatePresence, motion } from 'motion/react'

import { IconCheck, IconClock, IconLightBulb, IconStopFilled, IconX } from '@posthog/icons'

import { HogDotsSpinner } from './HogDotsSpinner'
import { EASE_OUT } from './hogTurnWorkUtils'

export function HogWorkStatusIcon({
    status,
}: {
    status: 'running' | 'done' | 'failed' | 'stopped' | 'thought' | 'waiting'
}): JSX.Element {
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
                        <HogDotsSpinner />
                    ) : status === 'failed' ? (
                        <IconX aria-label="Failed" />
                    ) : status === 'stopped' ? (
                        <IconStopFilled aria-label="Stopped" />
                    ) : status === 'thought' ? (
                        <IconLightBulb aria-hidden />
                    ) : status === 'waiting' ? (
                        <IconClock aria-hidden />
                    ) : (
                        <IconCheck aria-label="Done" />
                    )}
                </motion.span>
            </AnimatePresence>
        </span>
    )
}
