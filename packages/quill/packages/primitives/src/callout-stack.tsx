import './callout-stack.css'

import * as React from 'react'

import { CalloutStackNavContext, type CalloutStackNavContextValue } from './callout'
import { cn } from './lib/utils'

/** How many callouts peek out under the front one. The rest wait, hidden, behind them. */
const PEEK_DEPTH = 2

type CalloutStackProps = Omit<React.ComponentProps<'div'>, 'children'> & {
    /** `Callout` elements. Give each a stable `key`, so the stack keeps its place when one is dismissed. */
    children?: React.ReactNode
    /** The callouts drop into the stack one after another when it mounts. Skipped under reduced motion. */
    animateIn?: boolean
    /** Zero-based position of the front callout, for a controlled stack. */
    index?: number
    /** Starting position of the front callout, for an uncontrolled stack. */
    defaultIndex?: number
    onIndexChange?: (index: number) => void
    previousLabel?: string
    nextLabel?: string
    /** Accessible name of the navigation group. Receives the one-based position. */
    positionLabel?: (position: number, count: number) => string
}

const defaultPositionLabel = (position: number, count: number): string => `Message ${position} of ${count}`

/**
 * Shows several callouts in the space of one: the front callout in full, the
 * next ones peeking out under it, and previous and next buttons beside the
 * front callout's close button. Navigation wraps around, so a button never
 * becomes disabled while it has focus.
 *
 * The caller owns dismissal, as with a lone Callout: remove the child and the
 * one behind it moves to the front.
 */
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

    const rootRef = React.useRef<HTMLDivElement>(null)
    React.useImperativeHandle(ref, () => rootRef.current!, [])
    const pendingFocus = React.useRef<'previous' | 'next' | null>(null)

    // The buttons belong to the front callout, so a click remounts them in the next one: move focus with them.
    // This runs in the stack, not the buttons, because the items lift `inert` in their own effects, which run first.
    React.useLayoutEffect(() => {
        const direction = pendingFocus.current
        if (direction) {
            pendingFocus.current = null
            rootRef.current
                ?.querySelector<HTMLElement>(
                    `[data-slot='callout-stack-item'][data-depth='0'] [data-slot='callout-stack-nav'] [data-direction='${direction}']`
                )
                ?.focus()
        }
    }, [front])

    const goTo = (next: number, direction: 'previous' | 'next'): void => {
        const wrapped = (next + count) % count
        pendingFocus.current = direction
        if (indexProp === undefined) {
            setUncontrolledIndex(wrapped)
        }
        onIndexChange?.(wrapped)
    }

    const nav: CalloutStackNavContextValue = {
        position: front + 1,
        count,
        previousLabel,
        nextLabel,
        positionLabel,
        onPrevious: () => goTo(front - 1, 'previous'),
        onNext: () => goTo(front + 1, 'next'),
    }

    if (count === 0) {
        return null
    }

    return (
        <div
            ref={rootRef}
            data-slot="callout-stack"
            data-peek={Math.min(count - 1, PEEK_DEPTH)}
            data-animate-in={animateIn || undefined}
            className={cn('quill-callout-stack', className)}
            {...props}
        >
            {items.map((item, i) => {
                // Distance behind the front callout, counting forward and wrapping, so "next" brings depth 1 forward.
                const depth = (i - front + count) % count
                return (
                    <CalloutStackItem key={item.key ?? i} depth={depth}>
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

function CalloutStackItem({ depth, children }: { depth: number; children: React.ReactNode }): React.ReactElement {
    const ref = React.useRef<HTMLDivElement>(null)
    const isFront = depth === 0

    // Set `inert` on the element: React 18 drops a boolean `inert` prop and React 19 drops an empty string.
    React.useLayoutEffect(() => {
        ref.current?.toggleAttribute('inert', !isFront)
    }, [isFront])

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
