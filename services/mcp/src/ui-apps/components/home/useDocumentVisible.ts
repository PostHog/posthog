import { useEffect, useState } from 'react'

function documentVisible(): boolean {
    return typeof document === 'undefined' || document.visibilityState !== 'hidden'
}

export function useDocumentVisible(): boolean {
    const [visible, setVisible] = useState(documentVisible)

    useEffect(() => {
        const onVisibilityChange = (): void => setVisible(documentVisible())
        document.addEventListener('visibilitychange', onVisibilityChange)
        return () => document.removeEventListener('visibilitychange', onVisibilityChange)
    }, [])

    return visible
}
