import { useActions, useMountedLogic } from 'kea'
import { motion } from 'motion/react'
import { useEffect, useState } from 'react'

import { hogTurnsLogic } from './hogTurnsLogic'
import { SETTLE_DELAY_S } from './hogTurnWorkUtils'

export function HogAnswerReveal({ turn, children }: { turn?: string; children: React.ReactNode }): JSX.Element {
    const turns = useMountedLogic(hogTurnsLogic)
    const { touchTurn } = useActions(hogTurnsLogic)
    const [cached] = useState(() => (turn ? turns.values.turns[turn] : undefined))
    useEffect(() => {
        if (turn) {
            touchTurn(turn)
        }
    }, [turn, touchTurn])
    const reveal = Boolean(cached?.settle)
    const delay = cached?.open ? SETTLE_DELAY_S : 0.12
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
