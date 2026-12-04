import { motion } from 'motion/react'
import { useState } from 'react'

import { SETTLE_DELAY_S } from './HogTurnWork'
import { peekTurn } from './turnWorkCache'

export function HogAnswerReveal({ thread, children }: { thread?: string; children: React.ReactNode }): JSX.Element {
    const [turn] = useState(() => (thread ? peekTurn(thread) : undefined))
    const reveal = Boolean(turn?.settle)
    const delay = turn?.open ? SETTLE_DELAY_S : 0.12
    return (
        <motion.div
            className={reveal ? 'overflow-hidden' : undefined}
            initial={reveal ? { height: 0, opacity: 0 } : false}
            animate={{ height: 'auto', opacity: 1, transitionEnd: { overflow: 'visible' } }}
            transition={{
                height: { duration: 0.32, delay, ease: [0.77, 0, 0.175, 1] },
                opacity: { duration: 0.28, delay: delay + 0.1, ease: [0.23, 1, 0.32, 1] },
            }}
        >
            {children}
        </motion.div>
    )
}
