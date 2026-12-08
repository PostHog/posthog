export interface TileCarry {
    cancel: () => void
}

interface CarryTileProps {
    grid: Element
    clientX: number
    clientY: number
    onDrop: () => void
    onCancel: () => void
}

function dispatchMouse(target: EventTarget, type: string, clientX: number, clientY: number, buttons: number): void {
    target.dispatchEvent(
        new MouseEvent(type, { bubbles: true, cancelable: true, view: window, clientX, clientY, button: 0, buttons })
    )
}

function swallowEvent(event: Event): void {
    event.preventDefault()
    event.stopPropagation()
}

export function carryTile({ grid, clientX, clientY, onDrop, onCancel }: CarryTileProps): TileCarry {
    const gridRect = grid.getBoundingClientRect()
    const offsetX = clientX - gridRect.left
    const offsetY = clientY - gridRect.top
    let carrying = true
    let pointerX = clientX
    let pointerY = clientY

    const stop = (): void => {
        carrying = false
        window.removeEventListener('mouseup', drop, { capture: true })
        window.removeEventListener('keydown', cancelOnEscape, { capture: true })
        window.removeEventListener('mousemove', trackPointer, { capture: true })
        document.removeEventListener('scroll', followScroll, { capture: true })
    }

    function trackPointer(event: MouseEvent): void {
        pointerX = event.clientX
        pointerY = event.clientY
    }

    function followScroll(): void {
        dispatchMouse(document, 'mousemove', pointerX, pointerY, 1)
    }

    function drop(event: MouseEvent): void {
        if (event.button !== 0) {
            return
        }
        window.addEventListener('click', swallowEvent, { capture: true, once: true })
        window.setTimeout(() => window.removeEventListener('click', swallowEvent, { capture: true }), 0)
        trackPointer(event)
        // This release has to reach react-grid-layout to end the drag. Only the click that follows is swallowed.
        stop()
        onDrop()
    }

    const cancel = (): void => {
        if (!carrying) {
            return
        }
        stop()
        // Called before the release, so the grid's drag stop handler already sees the move as canceled.
        onCancel()
        const rect = grid.getBoundingClientRect()
        const x = rect.left + offsetX
        const y = rect.top + offsetY
        dispatchMouse(document, 'mousemove', x, y, 1)
        dispatchMouse(document, 'mouseup', x, y, 0)
    }

    function cancelOnEscape(event: KeyboardEvent): void {
        if (event.key === 'Escape') {
            swallowEvent(event)
            cancel()
        }
    }

    window.addEventListener('mouseup', drop, { capture: true })
    window.addEventListener('keydown', cancelOnEscape, { capture: true })
    window.addEventListener('mousemove', trackPointer, { capture: true, passive: true })
    // Scroll events do not bubble, so capture catches the scene's own scroll container too.
    document.addEventListener('scroll', followScroll, { capture: true, passive: true })

    return { cancel }
}
