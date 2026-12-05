import { useEffect, useRef, useState } from 'react'

/**
 * Canonical descriptions run to a paragraph. One line is enough to recognise the scout; the rest
 * is there on a click for the reader who wants the full brief.
 */
export function ScoutDescription({ text }: { text: string }): JSX.Element {
    const ref = useRef<HTMLParagraphElement | null>(null)
    const [expanded, setExpanded] = useState(false)
    const [truncatable, setTruncatable] = useState(false)

    // Measure whether the clamp actually hides anything, mirroring FlagDescription in feature
    // flags. Runs while the paragraph is still clamped, so the toggle only appears when there is
    // more to reveal.
    useEffect(() => {
        if (ref.current) {
            setTruncatable(ref.current.scrollHeight > ref.current.clientHeight)
        }
    }, [text])

    const paragraph = (
        <p ref={ref} className={`mb-0 text-sm leading-snug text-secondary ${expanded ? '' : 'line-clamp-1'}`}>
            {text}
        </p>
    )

    // A description that fits on one line stays plain text — no control that changes nothing on click.
    if (!truncatable) {
        return paragraph
    }

    return (
        <button
            type="button"
            className="group w-full cursor-pointer text-left"
            aria-expanded={expanded}
            onClick={() => setExpanded((value) => !value)}
        >
            {paragraph}
            <span className="text-xs text-muted group-hover:text-primary">{expanded ? 'Show less' : 'Show more'}</span>
        </button>
    )
}
