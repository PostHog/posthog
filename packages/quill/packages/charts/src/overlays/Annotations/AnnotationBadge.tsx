/* eslint-disable react/forbid-dom-props -- pixel positions from the chart scales, colors from the chart theme */
import React, { useEffect, useRef, useState } from 'react'

interface AnnotationBadgeProps {
    /** Key under which the overlay finds this badge's element, to anchor the popover on it. */
    time: number
    x: number
    y: number
    /** Zero makes the badge an add target, which stays hidden until it is hovered or active. */
    count: number
    emoji: string | null
    active: boolean
    locked: boolean
    color: string
    backgroundColor: string
    badgeRefs: React.MutableRefObject<Map<number, HTMLButtonElement>>
    onMouseEnter: () => void
    onMouseLeave: (point: { x: number; y: number }) => void
    onClick: () => void
}

// Literal class strings (no runtime concat) so Tailwind's source scan sees every utility.
const BUTTON_CLASS =
    'absolute flex items-center justify-center size-6 p-0 m-0 cursor-pointer appearance-none bg-transparent border-0 -translate-x-1/2 -translate-y-1/2'
const FACE_CLASS =
    'inline-flex items-center justify-center box-border rounded-full border-2 border-solid font-bold leading-none select-none pointer-events-none transition-transform duration-200 motion-reduce:transition-none'
const COUNT_FACE_CLASS = 'h-4.5 min-w-4.5 px-0.5 text-[0.625rem]'
const ADD_FACE_CLASS = 'size-4.5'
const EMOJI_FACE_CLASS = 'h-6 min-w-6 text-base'
// A blurred halo of the chart background hugs the glyph, where a solid disc would hide the axis line
// behind it. The color arrives through a custom property, so no theme value is written into the filter.
const EMOJI_HALO_FILTER =
    'drop-shadow(0 0 1px var(--hog-chart-annotation-halo)) drop-shadow(0 0 2px var(--hog-chart-annotation-halo)) drop-shadow(0 0 3px var(--hog-chart-annotation-halo))'

export function AnnotationBadge({
    time,
    x,
    y,
    count,
    emoji,
    active,
    locked,
    color,
    backgroundColor,
    badgeRefs,
    onMouseEnter,
    onMouseLeave,
    onClick,
}: AnnotationBadgeProps): React.ReactElement {
    const [hovered, setHovered] = useState(false)
    const buttonRef = useRef<HTMLButtonElement>(null)

    useEffect(() => {
        const el = buttonRef.current
        if (el) {
            badgeRefs.current.set(time, el)
        }
        return () => {
            badgeRefs.current.delete(time)
        }
    }, [time, badgeRefs])

    const isAddTarget = count === 0
    const shown = active || hovered || !isAddTarget
    const showsEmoji = !isAddTarget && emoji !== null
    const outline = active && locked ? `0.125rem solid ${color}` : undefined

    return (
        <button
            ref={buttonRef}
            type="button"
            className={BUTTON_CLASS}
            data-attr={isAddTarget ? 'hog-chart-annotation-add-target' : 'hog-chart-annotation-badge'}
            data-hog-charts-interactive-overlay
            style={{ left: x, top: y }}
            onMouseEnter={() => {
                setHovered(true)
                onMouseEnter()
            }}
            onMouseLeave={(event) => {
                setHovered(false)
                onMouseLeave({ x: event.clientX, y: event.clientY })
            }}
            onClick={onClick}
        >
            {showsEmoji ? (
                <span
                    className={`${FACE_CLASS} ${EMOJI_FACE_CLASS} ${shown ? 'scale-100' : 'scale-0'}`}
                    style={
                        {
                            '--hog-chart-annotation-halo': backgroundColor,
                            borderColor: 'transparent',
                            outline,
                            filter: EMOJI_HALO_FILTER,
                        } as React.CSSProperties
                    }
                >
                    {emoji}
                </span>
            ) : (
                <span
                    className={`${FACE_CLASS} ${isAddTarget ? ADD_FACE_CLASS : COUNT_FACE_CLASS} ${shown ? 'scale-100' : 'scale-0'}`}
                    style={{ color: backgroundColor, backgroundColor: color, borderColor: backgroundColor, outline }}
                >
                    {isAddTarget ? (
                        <svg
                            aria-hidden="true"
                            className="size-3.5"
                            viewBox="0 0 24 24"
                            fill="none"
                            stroke="currentColor"
                            strokeWidth={1.5}
                            strokeLinecap="round"
                        >
                            <path d="M12 6.75v10.5M6.75 12h10.5" />
                        </svg>
                    ) : count < 10 ? (
                        count
                    ) : (
                        '9+'
                    )}
                </span>
            )}
        </button>
    )
}
