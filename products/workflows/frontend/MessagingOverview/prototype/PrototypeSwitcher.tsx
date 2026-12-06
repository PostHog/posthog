// PROTOTYPE (throwaway): the floating bar that flips between the two Overview layouts and the three row-open
// behaviours.
// It renders only in builds made with VITE_PROTOTYPE=1, so a stray merge cannot ship it.
import clsx from 'clsx'
import { useEffect } from 'react'

import { IconChevronLeft, IconChevronRight } from '@posthog/icons'

import { OPEN_MODES, PROTOTYPE_ENABLED, VARIANTS, setPrototypeParams, usePrototypeParams } from './prototypeParams'

function isTyping(target: EventTarget | null): boolean {
    const element = target as HTMLElement | null
    return (
        !!element &&
        (element.tagName === 'INPUT' ||
            element.tagName === 'TEXTAREA' ||
            element.tagName === 'SELECT' ||
            element.isContentEditable ||
            !!element.closest?.('[contenteditable="true"]'))
    )
}

const pill =
    'flex items-center gap-1 rounded-full border border-white/15 bg-[#16181f] text-white shadow-[0_10px_32px_rgba(0,0,0,0.45)]'
const iconButton =
    'flex size-8 cursor-pointer items-center justify-center rounded-full text-lg text-white/80 hover:bg-white/15 hover:text-white'

export function PrototypeSwitcher(): JSX.Element | null {
    const { variant, open } = usePrototypeParams()
    const index = VARIANTS.findIndex((v) => v.key === variant)
    const current = VARIANTS[index]
    const step = (by: number): void =>
        setPrototypeParams({
            variant: VARIANTS[(index + by + VARIANTS.length) % VARIANTS.length].key,
            section: '',
            sub: '',
        })

    useEffect(() => {
        if (!PROTOTYPE_ENABLED) {
            return
        }
        const onKey = (event: KeyboardEvent): void => {
            if (isTyping(event.target) || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) {
                return
            }
            if (document.querySelector('[data-attr="prototype-open-message"]')) {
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
            <div className={clsx(pill, 'p-1')}>
                <span className="ml-1 rounded-full bg-[#f54e00] px-2 py-0.5 text-[10px] font-bold tracking-wider">
                    PROTOTYPE
                </span>
                <button type="button" aria-label="Previous layout" className={iconButton} onClick={() => step(-1)}>
                    <IconChevronLeft />
                </button>
                <div className="flex min-w-64 flex-col items-center px-1 text-center leading-tight">
                    <span className="text-[10px] uppercase tracking-wider text-white/55">Overview layout · ← →</span>
                    <span className="whitespace-nowrap text-sm font-semibold" data-attr="prototype-variant-label">
                        {current.key} · {current.name}
                    </span>
                </div>
                <button type="button" aria-label="Next layout" className={iconButton} onClick={() => step(1)}>
                    <IconChevronRight />
                </button>
            </div>
            <div className={clsx(pill, 'p-1 pl-3')} role="radiogroup" aria-label="Row click opens">
                <span className="mr-1 whitespace-nowrap text-[10px] uppercase tracking-wider text-white/55">
                    Row click
                </span>
                {OPEN_MODES.map((mode) => (
                    <button
                        key={mode.key}
                        type="button"
                        role="radio"
                        aria-checked={open === mode.key}
                        className={clsx(
                            'cursor-pointer whitespace-nowrap rounded-full px-3 py-1.5 text-xs font-semibold',
                            open === mode.key ? 'bg-white text-[#16181f]' : 'text-white/75 hover:bg-white/15'
                        )}
                        onClick={() => setPrototypeParams({ open: mode.key })}
                        data-attr={`prototype-open-${mode.key}`}
                    >
                        {mode.label}
                    </button>
                ))}
            </div>
        </div>
    )
}
