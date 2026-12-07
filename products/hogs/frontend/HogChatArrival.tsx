import './hogChat.scss'

import { useLayoutEffect, useRef, useState } from 'react'

const GLOW_MS = 2400
const GROUP_MS = 1200

function runsOf(ids: string[], order: string[], seen: Map<string, number>): string[][] {
    const runs: string[][] = []
    let last = -2
    for (const id of ids) {
        const index = order.indexOf(id)
        const run = runs.at(-1)
        if (run && index === last + 1 && seen.get(id)! - seen.get(run[0])! < GROUP_MS) {
            run.push(id)
        } else {
            runs.push([id])
        }
        last = index
    }
    return runs
}

function HogChatArrivalRun({ ids }: { ids: string[] }): JSX.Element | null {
    const glow = useRef<HTMLDivElement>(null)
    const [done, setDone] = useState(false)
    const first = ids[0]
    const end = ids[ids.length - 1]
    useLayoutEffect(() => {
        setDone(false)
        const top = document.getElementById(first)
        const bottom = document.getElementById(end)
        const content = top?.offsetParent
        if (!top || !bottom || !content) {
            return
        }
        const measure = (): void => {
            const box = glow.current
            if (box) {
                box.style.top = `${top.offsetTop - 8}px`
                box.style.height = `${bottom.offsetTop + bottom.offsetHeight - top.offsetTop + 16}px`
            }
        }
        measure()
        const observer = new ResizeObserver(measure)
        observer.observe(content)
        const timer = window.setTimeout(() => {
            observer.disconnect()
            setDone(true)
        }, GLOW_MS)
        return () => {
            observer.disconnect()
            window.clearTimeout(timer)
        }
    }, [first, end])
    return done ? null : <div ref={glow} className="HogsChatArrival" aria-hidden />
}

export function HogChatArrival({ ids, order }: { ids: string[]; order: string[] }): JSX.Element {
    const seen = useRef(new Map<string, number>())
    const now = performance.now()
    for (const id of ids) {
        if (!seen.current.has(id)) {
            seen.current.set(id, now)
        }
    }
    const runs = runsOf(ids, order, seen.current).filter((run) => now - seen.current.get(run[0])! < GLOW_MS)
    return (
        <>
            {runs.map((run) => (
                <HogChatArrivalRun key={`${run[0]}-${seen.current.get(run[0])}`} ids={run} />
            ))}
        </>
    )
}
