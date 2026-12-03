import { useLayoutEffect, useState } from 'react'

export function useHogHeaderActions(slot = 'hogs-header-actions'): HTMLElement | null {
    const [header, setHeader] = useState<HTMLElement | null>(null)
    useLayoutEffect(() => {
        setHeader(document.getElementById(slot))
    }, [slot])
    return header
}
