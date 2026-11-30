import { RefObject, useEffect } from 'react'

function isFocusInStage(stage: RefObject<HTMLElement>): boolean {
    const focused = document.activeElement
    return !focused || focused === document.body || !!stage.current?.contains(focused)
}

export function useAdventStageKeys(
    stage: RefObject<HTMLElement>,
    isRevealing: boolean,
    finishReveal: () => void,
    dismiss: () => void
): void {
    useEffect(() => {
        const onKeyDown = (event: KeyboardEvent): void => {
            if (event.key === 'Tab' && isRevealing && isFocusInStage(stage)) {
                event.preventDefault()
                finishReveal()
                return
            }
            if (event.key !== 'Escape') {
                return
            }
            if (isRevealing) {
                finishReveal()
            } else {
                dismiss()
            }
        }
        window.addEventListener('keydown', onKeyDown)
        return () => window.removeEventListener('keydown', onKeyDown)
    }, [stage, isRevealing, finishReveal, dismiss])
}
