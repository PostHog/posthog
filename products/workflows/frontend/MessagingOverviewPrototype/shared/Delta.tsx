// PROTOTYPE (throwaway): change against the previous period of the same length.
import { delta } from '../prototypeData'

const TONE = {
    up: 'text-success',
    down: 'text-danger',
    flat: 'text-tertiary',
    new: 'text-accent',
}

export function Delta({
    current,
    previous,
    invert = false,
}: {
    current: number
    previous: number
    /** For rates where going up is bad, like bounces. */
    invert?: boolean
}): JSX.Element {
    const d = delta(current, previous)
    const tone = invert && (d.tone === 'up' || d.tone === 'down') ? (d.tone === 'up' ? 'down' : 'up') : d.tone
    return (
        <span className={`text-xs font-medium tabular-nums ${TONE[tone]}`} title="Against the previous period">
            {d.tone === 'up' ? '▲ ' : d.tone === 'down' ? '▼ ' : ''}
            {d.label}
        </span>
    )
}
