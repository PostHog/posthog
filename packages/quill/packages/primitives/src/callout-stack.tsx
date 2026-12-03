import './callout-stack.css'

import * as React from 'react'

import { CalloutStackNavContext } from './callout-stack-context'
import { CalloutStackNav, type CalloutStackNavDirection } from './callout-stack-nav'
import { cn } from './lib/utils'

const PEEK_DEPTH = 2

type CalloutStackProps = Omit<React.ComponentProps<'div'>, 'children'> & {
    /** `Callout` elements. Give each a stable `key`, so the stack keeps its place when one is dismissed. */
    children?: React.ReactNode
    /** The callouts drop into the stack one after another when it mounts. Skipped under reduced motion. */
    animateIn?: boolean
    index?: number
    defaultIndex?: number
    onIndexChange?: (index: number) => void
    previousLabel?: string
    nextLabel?: string
    positionLabel?: (position: number, count: number) => string
}

const defaultPositionLabel = (position: number, count: number): string => `Message ${position} of ${count}`

/** Navigation wraps around, so a button never becomes disabled while it has focus. */
const CalloutStack = React.forwardRef<HTMLDivElement, CalloutStackProps>(function CalloutStack(
    {
        className,
        children,
        animateIn = false,
        index: indexProp,
        defaultIndex = 0,
        onIndexChange,
        previousLabel = 'Previous message',
        nextLabel = 'Next message',
        positionLabel = defaultPositionLabel,
        ...props
    },
    ref
) {
    const items = React.Children.toArray(children).filter(React.isValidElement)
    const count = items.length

    const [uncontrolledIndex, setUncontrolledIndex] = React.useState(defaultIndex)
    const requestedIndex = indexProp ?? uncontrolledIndex
    // Dismissing the last callout leaves the index past the end, so clamp it rather than store a correction.
    const front = Math.max(0, Math.min(requestedIndex, count - 1))

    const pendingFocus = React.useRef<CalloutStackNavDirection | null>(null)

    const onNavigate = (direction: CalloutStackNavDirection): void => {
        const wrapped = (front + (direction === 'next' ? 1 : -1) + count) % count
        pendingFocus.current = direction
        if (indexProp === undefined) {
            setUncontrolledIndex(wrapped)
        }
        onIndexChange?.(wrapped)
    }

    const nav = (
        <CalloutStackNav
            position={front + 1}
            count={count}
            previousLabel={previousLabel}
            nextLabel={nextLabel}
            positionLabel={positionLabel}
            onNavigate={onNavigate}
        />
    )

    if (count === 0) {
        return null
    }

    return (
        <div
            ref={ref}
            data-slot="callout-stack"
            data-peek={Math.min(count - 1, PEEK_DEPTH)}
            data-animate-in={animateIn || undefined}
            className={cn('quill-callout-stack', className)}
            {...props}
        >
            {items.map((item, i) => {
                const depth = (i - front + count) % count
                return (
                    <CalloutStackItem key={item.key ?? i} depth={depth} pendingFocus={pendingFocus}>
                        {depth === 0 && count > 1 ? (
                            <CalloutStackNavContext.Provider value={nav}>{item}</CalloutStackNavContext.Provider>
                        ) : (
                            item
                        )}
                    </CalloutStackItem>
                )
            })}
        </div>
    )
})

function CalloutStackItem({
    depth,
    pendingFocus,
    children,
}: {
    depth: number
    pendingFocus: React.MutableRefObject<CalloutStackNavDirection | null>
    children: React.ReactNode
}): React.ReactElement {
    const ref = React.useRef<HTMLDivElement>(null)
    const isFront = depth === 0

    React.useLayoutEffect(() => {
        // Set `inert` on the element: React 18 drops a boolean `inert` prop and React 19 drops an empty string.
        ref.current?.toggleAttribute('inert', !isFront)
        // The buttons belong to the front callout, so a click remounts them here. Focus can land only once `inert` is off.
        if (isFront && pendingFocus.current) {
            ref.current
                ?.querySelector<HTMLElement>(
                    `[data-slot='callout-stack-nav'] [data-direction='${pendingFocus.current}']`
                )
                ?.focus()
            pendingFocus.current = null
        }
    }, [isFront, pendingFocus])

    return (
        <div
            ref={ref}
            data-slot="callout-stack-item"
            data-depth={depth > PEEK_DEPTH ? 'rest' : depth}
            aria-hidden={isFront ? undefined : true}
            className="quill-callout-stack__item"
        >
            {children}
        </div>
    )
}

export { CalloutStack, type CalloutStackProps }
