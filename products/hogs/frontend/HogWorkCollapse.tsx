import './hogTurnWork.scss'

import { motion } from 'motion/react'

import { EASE_OUT } from './hogTurnWorkUtils'

export function HogWorkCollapse({
    open,
    id,
    children,
}: {
    open: boolean
    id?: string
    children: React.ReactNode
}): JSX.Element | null {
    return open ? (
        <motion.div
            id={id}
            className="HogsWork__collapse"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            transition={{ duration: 0.12, ease: EASE_OUT }}
        >
            {children}
        </motion.div>
    ) : null
}
