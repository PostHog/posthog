// PROTOTYPE (throwaway): the inspector as a wide panel that slides over the page from the right.
import { useEffect } from 'react'

import { MessageInspector } from './MessageInspector'
import { usePrototypeState } from './PrototypeState'

export function InspectorSlideOver(): JSX.Element | null {
    const { selected, select } = usePrototypeState()
    useEffect(() => {
        const onKey = (event: KeyboardEvent): void => {
            if (event.key === 'Escape') {
                select(null)
            }
        }
        window.addEventListener('keydown', onKey)
        return () => window.removeEventListener('keydown', onKey)
    }, [select])
    if (!selected) {
        return null
    }
    return (
        <>
            <div className="fixed inset-0 z-[1000] bg-black/20" onClick={() => select(null)} aria-hidden />
            <aside
                className="@container/inspector fixed inset-y-0 right-0 z-[1001] w-[min(48vw,52rem)] min-w-[34rem] overflow-y-auto border-l bg-surface-primary p-6 pb-24 shadow-xl"
                aria-label={`${selected.name} details`}
            >
                <MessageInspector message={selected} onClose={() => select(null)} />
            </aside>
        </>
    )
}
