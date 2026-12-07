import { useActions, useMountedLogic } from 'kea'
import { motion } from 'motion/react'
import { useEffect, useState } from 'react'

import { hogTurnsLogic } from './hogTurnsLogic'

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
    return (
        <motion.div
            initial={reveal ? { opacity: 0 } : false}
            animate={{ opacity: 1 }}
            transition={{ opacity: { duration: 0.28, delay: 0.22, ease: [0.23, 1, 0.32, 1] } }}
        >
            {children}
        </motion.div>
    )
}
