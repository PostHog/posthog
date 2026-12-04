// PROTOTYPE (throwaway, branch prototype/messaging-overview only): the floating variant and data-state switcher.
// It renders only in builds made with VITE_PROTOTYPE=1, so a stray merge cannot ship it.
import { useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect } from 'react'

import { IconChevronLeft, IconChevronRight } from '@posthog/icons'

export const PROTOTYPE_ENABLED = process.env.VITE_PROTOTYPE === '1'

export const VARIANTS = [
    { key: 'A1', name: 'Revamped Hub' },
    { key: 'A2', name: 'Visual Signals' },
] as const
export type VariantKey = (typeof VARIANTS)[number]['key']
export type DataState = 'data' | 'empty'

const STATE_LABEL: Record<DataState, string> = { data: 'Has data', empty: 'No data · onboarding' }

export function usePrototypeParams(): { variant: VariantKey; state: DataState } {
    const { searchParams } = useValues(router)
    if (!PROTOTYPE_ENABLED) {
        return { variant: 'A1', state: 'data' }
    }
    const requested = searchParams.variant === 'A' ? 'A1' : searchParams.variant
    const variant = VARIANTS.find((v) => v.key === requested)?.key ?? 'A1'
    const state: DataState = searchParams.state === 'empty' ? 'empty' : 'data'
    return { variant, state }
}

function setParams(next: { variant?: VariantKey; state?: DataState }): void {
    const { location, searchParams, hashParams } = router.values
    router.actions.replace(location.pathname, { ...searchParams, ...next }, hashParams)
}

function isTyping(target: EventTarget | null): boolean {
    const element = target as HTMLElement | null
    return !!element && (element.tagName === 'INPUT' || element.tagName === 'TEXTAREA' || element.isContentEditable)
}

const pill =
    'flex items-center gap-1 rounded-full border border-white/20 bg-[#1d1f27] px-1.5 py-1 text-white shadow-[0_6px_24px_rgba(0,0,0,0.35)]'
const iconButton = 'flex size-7 items-center justify-center rounded-full hover:bg-white/15 cursor-pointer'

export function PrototypeSwitcher(): JSX.Element | null {
    const { variant, state } = usePrototypeParams()
    const index = VARIANTS.findIndex((v) => v.key === variant)
    const current = VARIANTS[index]
    const step = (by: number): void =>
        setParams({ variant: VARIANTS[(index + by + VARIANTS.length) % VARIANTS.length].key, state })

    useEffect(() => {
        const onKey = (event: KeyboardEvent): void => {
            if (isTyping(event.target) || event.metaKey || event.ctrlKey || event.altKey) {
                return
            }
            if (event.key === 'ArrowLeft') {
                step(-1)
            } else if (event.key === 'ArrowRight') {
                step(1)
            }
        }
        window.addEventListener('keydown', onKey)
        return () => window.removeEventListener('keydown', onKey)
    })

    if (!PROTOTYPE_ENABLED) {
        return null
    }

    return (
        <div
            className="fixed bottom-5 left-1/2 z-[2000] flex -translate-x-1/2 items-center gap-2"
            data-attr="prototype-switcher"
        >
            <div className={pill}>
                <button type="button" aria-label="Previous variant" className={iconButton} onClick={() => step(-1)}>
                    <IconChevronLeft />
                </button>
                <div className="flex min-w-48 flex-col items-center px-1 text-center leading-tight">
                    <span className="text-[10px] uppercase tracking-wider text-white/60">Prototype · Messaging</span>
                    <span className="text-sm font-semibold whitespace-nowrap">
                        {current.key} · {current.name}
                    </span>
                </div>
                <button type="button" aria-label="Next variant" className={iconButton} onClick={() => step(1)}>
                    <IconChevronRight />
                </button>
            </div>
            <button
                type="button"
                className={`${pill} cursor-pointer px-3 py-2 text-sm font-semibold whitespace-nowrap hover:bg-[#2a2d38]`}
                onClick={() => setParams({ variant, state: state === 'data' ? 'empty' : 'data' })}
                aria-label="Toggle sample data"
            >
                <span className={`size-2 rounded-full ${state === 'data' ? 'bg-[#3fb950]' : 'bg-[#f0b429]'}`} />
                <span>{STATE_LABEL[state]}</span>
            </button>
        </div>
    )
}
