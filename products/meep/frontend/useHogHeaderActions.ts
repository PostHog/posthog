import { useLayoutEffect, useState } from 'react'

export function useHogHeaderActions(): HTMLElement | null {
    const [header, setHeader] = useState<HTMLElement | null>(null)
    useLayoutEffect(() => {
        setHeader(document.getElementById('meep-header-actions'))
    }, [])
    return header
}
