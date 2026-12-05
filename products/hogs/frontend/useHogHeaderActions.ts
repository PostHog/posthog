import { createContext, useContext, useLayoutEffect, useState } from 'react'

export interface HogSlots {
    header: HTMLElement | null
    composer: HTMLElement | null
}

export const HogSlotsContext = createContext<HogSlots>({ header: null, composer: null })

export function useHogHeaderActions(): HTMLElement | null {
    return useContext(HogSlotsContext).header
}

export function useHogComposerSlot(): HTMLElement | null {
    return useContext(HogSlotsContext).composer
}

export function useDocumentSlot(id: string): HTMLElement | null {
    const [slot, setSlot] = useState<HTMLElement | null>(null)
    useLayoutEffect(() => {
        setSlot(document.getElementById(id))
    }, [id])
    return slot
}
