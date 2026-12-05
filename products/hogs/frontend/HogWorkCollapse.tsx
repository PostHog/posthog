import './hogTurnWork.scss'

import { AnimatePresence, motion } from 'motion/react'

import { EASE_IN_OUT, EASE_OUT } from './hogTurnWorkUtils'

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

export function HogWorkCollapse({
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
