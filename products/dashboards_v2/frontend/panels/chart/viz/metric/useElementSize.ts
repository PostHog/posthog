import { useEffect, useState } from 'react'

// Which format fits depends on the value's length, which no CSS container query can read.
// A callback ref, because MetricViz mounts its measured element only once a value arrives.
export function useElementSize<T extends HTMLElement>(): [
    (element: T | null) => void,
    { width: number; height: number },
] {
    const [element, setElement] = useState<T | null>(null)
    const [size, setSize] = useState({ width: 0, height: 0 })
    useEffect(() => {
        if (!element) {
            return
        }
        const observer = new ResizeObserver(([entry]) =>
            setSize({ width: entry.contentRect.width, height: entry.contentRect.height })
        )
        observer.observe(element)
        return () => observer.disconnect()
    }, [element])
    return [setElement, size]
}
