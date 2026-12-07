import { useLayoutEffect, useMemo, useRef, useState } from 'react'

/**
 * What the two-row header's first row folds, in the order it folds them. `QuillSceneHeader` sets a `data-fold-*`
 * attribute for each, and the parts of the row hide or shorten themselves in CSS, so a step and the measurement after
 * it happen in one render.
 */
export interface SceneHeaderFit {
    /** 1. Crumbs before the name keep only their icons. */
    crumbsCompact: boolean
    /** 2. The menus fold into one Menu button. */
    menusFolded: boolean
    /** 3. The gear hides, the actions before the page primary move into ⋯, and the Menu button drops its label. */
    actionsFolded: boolean
}

const STEPS = 3
/** The name shortens to this width before the first step. The header spec sets the name's floor at 140px. */
const NAME_FLOOR_PX = 140
/** Extra room a step needs before it unfolds, so a row at the boundary does not switch on every resize. */
const UNFOLD_MARGIN_PX = 8

/**
 * How far the consistent scene header's first row has folded. While the scene name would shorten below 140px or the
 * row would overflow, the row folds one more step. When the row has room for the step before, it unfolds. Past the last
 * step the name shortens further. Returns null without a slot.
 *
 * Custom: a container query sees the scene's width, not what this scene's name, menus and actions need, so a fixed
 * width folds one scene too early and another too late. This measures the row instead. It reaches the row through the
 * menu bar slot, so it relies on the slot sitting in the row's flexible title column.
 */
export function useSceneHeaderFit(slot: HTMLElement | null): SceneHeaderFit | null {
    const [step, setStep] = useState(0)
    // The width the row needs at each step, measured while the row was at that step, to decide when to unfold.
    const needed = useRef<number[]>([])

    useLayoutEffect(() => {
        const column = slot?.parentElement
        const row = column?.parentElement
        if (!slot || !column || !row) {
            return
        }
        const measure = (): void => {
            const name = row.querySelector<HTMLElement>('[data-attr="scene-name"] .truncate')
            // Negative when the name is already shorter than its floor.
            const nameGive = name ? name.clientWidth - Math.min(name.scrollWidth, NAME_FLOOR_PX) : 0
            const columnBox = column.getBoundingClientRect()
            const contentEnds = [...column.children]
                .map((child) => child.getBoundingClientRect())
                .filter((box) => box.width > 0)
                .map((box) => box.right)
            const free = columnBox.right - (contentEnds.length ? Math.max(...contentEnds) : columnBox.left)
            const overflow = Math.max(0, row.scrollWidth - row.clientWidth)
            const slack = free + nameGive - overflow
            needed.current[step] = row.clientWidth - slack
            // Move only from the step this measurement saw, so two measurements of one layout move one step.
            if (slack < -1 && step < STEPS) {
                setStep((current) => (current === step ? step + 1 : current))
                return
            }
            const neededBefore = needed.current[step - 1]
            if (step > 0 && neededBefore !== undefined && row.clientWidth - neededBefore >= UNFOLD_MARGIN_PX) {
                setStep((current) => (current === step ? step - 1 : current))
            }
        }
        measure()
        // The column changes size when the crumbs or the actions do, and the slot when the menus do.
        const observer = new ResizeObserver(measure)
        observer.observe(row)
        observer.observe(column)
        observer.observe(slot)
        return () => observer.disconnect()
    }, [slot, step])

    return useMemo(
        () => (slot ? { crumbsCompact: step >= 1, menusFolded: step >= 2, actionsFolded: step >= 3 } : null),
        [slot, step]
    )
}
