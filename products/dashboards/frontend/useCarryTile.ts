import { useCallback, useEffect, useRef } from 'react'
import type { MutableRefObject, RefObject } from 'react'

import { type TileCarry, carryTile } from './carryTile'

export type TileCarryInput = 'drag' | 'canceled'
export type TileCarryKind = 'move' | 'resize'

interface UseCarryTileProps {
    containerRef: RefObject<HTMLElement>
    enabled: boolean
    /** Runs before the grid receives the release that ends a canceled gesture. */
    onCarryCanceled?: (kind: TileCarryKind) => void
}

export interface CarryTileControls {
    tileCarryInputRef: MutableRefObject<TileCarryInput>
    carryHeld: (target: HTMLElement | null, kind: TileCarryKind) => void
}

export function useCarryTile({ containerRef, enabled, onCarryCanceled }: UseCarryTileProps): CarryTileControls {
    const tileCarryInputRef = useRef<TileCarryInput>('drag')
    const carryRef = useRef<TileCarry | null>(null)
    const pressRef = useRef<{ x: number; y: number } | null>(null)
    const onCarryCanceledRef = useRef(onCarryCanceled)
    onCarryCanceledRef.current = onCarryCanceled

    const carryHeld = useCallback((target: HTMLElement | null, kind: TileCarryKind): void => {
        const press = pressRef.current
        const grid = target?.closest('.react-grid-item')?.parentElement
        if (carryRef.current || !press || !grid) {
            return
        }
        const finish = (finalInput: TileCarryInput): void => {
            carryRef.current = null
            tileCarryInputRef.current = finalInput
            // The drag stop handler reads the input once the release reaches react-grid-layout, after this handler.
            window.setTimeout(() => {
                tileCarryInputRef.current = 'drag'
            }, 0)
        }
        tileCarryInputRef.current = 'drag'
        carryRef.current = carryTile({
            grid,
            clientX: press.x,
            clientY: press.y,
            onDrop: () => finish('drag'),
            onCancel: () => {
                onCarryCanceledRef.current?.(kind)
                finish('canceled')
            },
        })
    }, [])

    useEffect(() => {
        const container = containerRef.current
        if (!enabled || !container) {
            return
        }

        const onMouseDown = (event: MouseEvent): void => {
            pressRef.current = event.button === 0 ? { x: event.clientX, y: event.clientY } : null
        }

        // A touch gesture ends with touchend and never sends the mouseup that ends a carry. Forget the last
        // mouse press, so that carryHeld does not start a carry for a touch drag or resize.
        const onTouchStart = (): void => {
            pressRef.current = null
        }

        container.addEventListener('mousedown', onMouseDown, { capture: true })
        container.addEventListener('touchstart', onTouchStart, { capture: true, passive: true })
        return () => {
            container.removeEventListener('mousedown', onMouseDown, { capture: true })
            container.removeEventListener('touchstart', onTouchStart, { capture: true })
            carryRef.current?.cancel()
        }
        // oxlint-disable-next-line react-hooks/exhaustive-deps -- containerRef is a stable ref object
    }, [enabled])

    return { tileCarryInputRef, carryHeld }
}
