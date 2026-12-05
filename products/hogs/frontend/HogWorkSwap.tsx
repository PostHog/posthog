import './hogTurnWork.scss'

import { AnimatePresence, motion } from 'motion/react'

import { EASE_OUT } from './hogTurnWorkUtils'

export function HogWorkSwap({
    id,
    children,
    className,
}: {
    id: string
    children: React.ReactNode
    className?: string
}): JSX.Element {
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
