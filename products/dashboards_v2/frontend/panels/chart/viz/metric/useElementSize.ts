import { useEffect, useRef, useState } from 'react'

// Which format fits depends on the value's length, which no CSS container query can read.
export function useElementSize<T extends HTMLElement>(): [React.RefObject<T>, { width: number; height: number }] {
    const ref = useRef<T>(null)
    const [size, setSize] = useState({ width: 0, height: 0 })
    useEffect(() => {
        const element = ref.current
        if (!element) {
            return
        }
        const observer = new ResizeObserver(([entry]) =>
            setSize({ width: entry.contentRect.width, height: entry.contentRect.height })
        )
        observer.observe(element)
        return () => observer.disconnect()
    }, [])
    return [ref, size]
}
