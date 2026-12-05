import './hogTurnWork.scss'

import { AnimatePresence } from 'motion/react'
import { useEffect, useRef } from 'react'

import type { Row } from './hogTurnWorkUtils'
import { HogWorkRow } from './HogWorkRow'

export function HogWorkList({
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
                    <HogWorkRow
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
