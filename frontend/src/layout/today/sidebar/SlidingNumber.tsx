import './sidebar.scss'

import { useState } from 'react'

export function SlidingNumber({ value }: { value: number }): JSX.Element {
    const [shown, setShown] = useState<{ value: number; from: number | null }>({ value, from: null })
    if (shown.value !== value) {
        setShown({ value, from: shown.value })
    }
    const direction = shown.from !== null && shown.from > value ? 'down' : 'up'
    return (
        <span className="SlidingNumber" data-direction={direction} translate="no">
            {shown.from !== null && (
                <span
                    key={`out:${shown.from}:${value}`}
                    className="SlidingNumber__out"
                    aria-hidden
                    onAnimationEnd={() => setShown({ value, from: null })}
                >
                    {shown.from}
                </span>
            )}
            <span key={`in:${value}`} className={shown.from !== null ? 'SlidingNumber__in' : undefined}>
                {value}
            </span>
        </span>
    )
}
