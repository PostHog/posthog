import { type ReactNode, useEffect, useState } from 'react'

import type { TaxonomyPick, TaxonomyValue } from './taxonomy'

export type TaxonomyRow = TaxonomyPick & { value?: TaxonomyValue }

export function sameItem(a: TaxonomyPick | undefined, b: TaxonomyPick | undefined): boolean {
    return !!a && !!b && a.kind === b.kind && a.item.key === b.item.key
}

export type TaxonomySelection = {
    selected: TaxonomyPick | undefined
    shown: TaxonomyPick | undefined
    building: TaxonomyPick | undefined
    back: () => void
    /** Selects the row the keyboard moved to. The keyboard crosses no other rows on its way, so the pane follows it. */
    follow: (row: TaxonomyRow | undefined) => void
    click: (row: TaxonomyPick) => void
    press: (row: TaxonomyRow) => void
    pickValue: (picked: TaxonomyPick, value: string) => void
    pick: (picked: TaxonomyPick) => void
}

/**
 * In the `split` variant a click selects a row and the details pane stays on it, so the pointer can cross other rows
 * on its way there. A second click, or Enter, picks it. Without `split`, every click picks.
 */
export function useTaxonomySelection({
    split,
    resetKey,
    remember,
    onPick,
    onPickValue,
    renderPicked,
}: {
    split: boolean
    /** Changes when the list changes, such as a new search, which clears the selection. */
    resetKey: string
    remember: (picked: TaxonomyPick) => void
    onPick: (picked: TaxonomyPick) => void
    onPickValue?: (picked: TaxonomyPick, value: string) => void
    renderPicked?: (picked: TaxonomyPick, back: () => void) => ReactNode
}): TaxonomySelection {
    const [selected, setSelected] = useState<TaxonomyPick>()
    const [building, setBuilding] = useState<TaxonomyPick>()

    useEffect(() => setSelected(undefined), [resetKey])

    const back = (): void => setBuilding(undefined)
    const select = (row: TaxonomyPick): void => {
        setSelected(row)
        setBuilding(undefined)
    }
    const pick = (picked: TaxonomyPick): void => {
        remember(picked)
        if (renderPicked?.(picked, back)) {
            setSelected(picked)
            setBuilding(picked)
        } else {
            onPick(picked)
        }
    }
    const pickValue = (picked: TaxonomyPick, value: string): void => {
        remember(picked)
        onPickValue?.(picked, value)
    }
    return {
        selected,
        shown: split ? (building ?? selected) : undefined,
        building,
        back,
        follow: (row) => {
            if (split && row && !row.value) {
                select({ kind: row.kind, item: row.item })
            }
        },
        click: (row) => (split && !sameItem(selected, row) ? select(row) : pick(row)),
        press: ({ value, ...row }) => (value ? pickValue(row, value.value) : pick(row)),
        pickValue,
        pick,
    }
}
