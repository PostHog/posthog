import './callout-stack.css'

import { ChevronDownIcon } from 'lucide-react'
import * as React from 'react'

import { Button } from './button'
import {
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutIcon,
    CalloutTitle,
    defaultToneIcons,
    type CalloutTone,
} from './callout'
import { CalloutStackNavContext } from './callout-stack-context'
import { CalloutStackNav, type CalloutStackIndicator } from './callout-stack-nav'
import { cn } from './lib/utils'

const PEEK_DEPTH = 2

const TONE_SEVERITY: CalloutTone[] = ['destructive', 'warning', 'info', 'success', 'default']

type CalloutStackProps = Omit<React.ComponentProps<'div'>, 'children'> & {
    /** `Callout` elements. Give each a stable `key`, so the stack keeps its place when one is dismissed. */
    children?: React.ReactNode
    /**
     * `stack` shows one callout in front with the rest peeking behind it.
     * `summary` shows one callout that counts them, and lists them all when the user expands it.
     * `expand` is a stack with no navigation: a click on it unfolds every callout over the content below.
     */
    variant?: 'stack' | 'summary' | 'expand'
    /** In a `stack`, `count` shows previous and next buttons around `2/5`; `icons` shows one tone icon per callout. */
    indicator?: CalloutStackIndicator
    /** The callouts drop into the stack one after another when it mounts. Skipped under reduced motion. */
    animateIn?: boolean
    index?: number
    defaultIndex?: number
    onIndexChange?: (index: number) => void
    previousLabel?: string
    nextLabel?: string
    positionLabel?: (position: number, count: number) => string
    summaryLabel?: (count: number) => React.ReactNode
    showAllLabel?: string
    hideAllLabel?: string
    /** The `expand` variant's hidden toggle, for keyboard and screen reader users. */
    expandLabel?: (count: number) => string
}

const defaultPositionLabel = (position: number, count: number): string => `Message ${position} of ${count}`
const defaultSummaryLabel = (count: number): string => `${count} things need your attention`
const defaultExpandLabel = (count: number): string => `Show all ${count} messages`

/** A click on one of these inside a callout does its own job, so it does not unfold the stack. */
const INTERACTIVE_SELECTOR = 'a, button, input, select, textarea, [role="button"], [tabindex]'

const CALLOUT_SELECTOR =
    ':scope > [data-slot="callout-stack-item"] > .quill-callout, :scope > .quill-callout-stack-summary__list > .quill-callout'

/**
 * Reads each callout's tone from the DOM, because a child is often a wrapper around Callout,
 * so its props do not say the tone. Item leaves `data-tone` off the default tone.
 */
function useRenderedTones(container: React.RefObject<HTMLDivElement | null>, count: number): CalloutTone[] {
    const [tones, setTones] = React.useState<CalloutTone[]>(() => Array(count).fill('default'))
    React.useLayoutEffect(() => {
        const read = Array.from(container.current?.querySelectorAll<HTMLElement>(CALLOUT_SELECTOR) ?? []).map(
            (el) => (el.dataset.tone as CalloutTone | undefined) ?? 'default'
        )
        setTones((current) => (current.join() === read.join() ? current : read))
    })
    return tones
}

/** Navigation wraps around, so a button never becomes disabled while it has focus. */
const CalloutStack = React.forwardRef<HTMLDivElement, CalloutStackProps>(function CalloutStack(
    {
        className,
        children,
        variant = 'stack',
        indicator = 'count',
        animateIn = false,
        index: indexProp,
        defaultIndex = 0,
        onIndexChange,
        previousLabel = 'Previous message',
        nextLabel = 'Next message',
        positionLabel = defaultPositionLabel,
        summaryLabel = defaultSummaryLabel,
        showAllLabel = 'Show all',
        hideAllLabel = 'Hide',
        expandLabel = defaultExpandLabel,
        ...props
    },
    ref
) {
    const items = React.Children.toArray(children).filter(React.isValidElement)
    const count = items.length
    const containerRef = React.useRef<HTMLDivElement | null>(null)
    const setRefs = (node: HTMLDivElement | null): void => {
        containerRef.current = node
        if (typeof ref === 'function') {
            ref(node)
        } else if (ref) {
            ref.current = node
        }
    }
    const tones = useRenderedTones(containerRef, count)

    const [uncontrolledIndex, setUncontrolledIndex] = React.useState(defaultIndex)
    const requestedIndex = indexProp ?? uncontrolledIndex
    // Dismissing the last callout leaves the index past the end, so clamp it rather than store a correction.
    const front = Math.max(0, Math.min(requestedIndex, count - 1))

    const [expanded, setExpanded] = React.useState(false)
    // The `expand` variant holds its collapsed height while open, so the unfolded callouts float over the page.
    const [collapsedHeight, setCollapsedHeight] = React.useState<number | null>(null)
    const toggleExpanded = (next: boolean): void => {
        setCollapsedHeight(next ? (containerRef.current?.getBoundingClientRect().height ?? null) : null)
        setExpanded(next)
    }
    const summaryToggle = React.useRef<HTMLButtonElement>(null)

    // The expanded list floats over the page, so close it like a popover: on Escape or a press outside.
    React.useEffect(() => {
        if (!expanded) {
            return
        }
        const onKeyDown = (event: KeyboardEvent): void => {
            if (event.key === 'Escape') {
                toggleExpanded(false)
                summaryToggle.current?.focus()
            }
        }
        const onPointerDown = (event: PointerEvent): void => {
            if (!containerRef.current?.contains(event.target as Node)) {
                toggleExpanded(false)
            }
        }
        document.addEventListener('keydown', onKeyDown)
        document.addEventListener('pointerdown', onPointerDown)
        return () => {
            document.removeEventListener('keydown', onKeyDown)
            document.removeEventListener('pointerdown', onPointerDown)
        }
    }, [expanded])

    // A selector for the nav button to focus once the new front callout has mounted it.
    const pendingFocus = React.useRef<string | null>(null)

    const select = (next: number, focusSelector: string): void => {
        pendingFocus.current = focusSelector
        if (indexProp === undefined) {
            setUncontrolledIndex(next)
        }
        onIndexChange?.(next)
    }

    const nav = (
        <CalloutStackNav
            indicator={indicator}
            position={front + 1}
            count={count}
            tones={tones}
            previousLabel={previousLabel}
            nextLabel={nextLabel}
            positionLabel={positionLabel}
            onNavigate={(direction) =>
                select((front + (direction === 'next' ? 1 : -1) + count) % count, `[data-direction='${direction}']`)
            }
            onSelect={(i) => select(i, `[data-index='${i}']`)}
        />
    )

    if (count === 0) {
        return null
    }

    if (variant === 'summary' && count > 1) {
        const summaryTone = TONE_SEVERITY.find((tone) => tones.includes(tone)) ?? 'default'
        return (
            <div
                ref={setRefs}
                data-slot="callout-stack"
                data-variant="summary"
                className={cn('quill-callout-stack-summary', className)}
                {...props}
            >
                <Callout tone={summaryTone} toneLabel={null}>
                    <CalloutIcon />
                    <CalloutContent>
                        <div className="quill-callout-stack-summary__row">
                            <CalloutTitle>{summaryLabel(count)}</CalloutTitle>
                            <span aria-hidden className="quill-callout-stack-summary__tones">
                                {tones.map((tone, i) => {
                                    const Icon = defaultToneIcons[tone]
                                    return (
                                        <span key={i} data-tone={tone} className="quill-callout-stack__tone-icon">
                                            <Icon />
                                        </span>
                                    )
                                })}
                            </span>
                        </div>
                    </CalloutContent>
                    <CalloutActions>
                        <Button
                            ref={summaryToggle}
                            variant="outline"
                            aria-expanded={expanded}
                            onClick={() => toggleExpanded(!expanded)}
                        >
                            {expanded ? hideAllLabel : showAllLabel}
                            <ChevronDownIcon className="quill-callout-stack-summary__chevron" />
                        </Button>
                    </CalloutActions>
                </Callout>
                {/* Mounted while collapsed too, so the summary can read each callout's tone. It floats over the content below. */}
                <div className="quill-callout-stack-summary__list" hidden={!expanded}>
                    {items}
                </div>
            </div>
        )
    }

    if (variant === 'expand' && count > 1) {
        const isExpanded = expanded
        return (
            <div
                ref={setRefs}
                data-slot="callout-stack"
                data-variant="expand"
                data-expanded={isExpanded || undefined}
                className={cn('quill-callout-stack-expand', className)}
                style={
                    collapsedHeight == null
                        ? undefined
                        : ({
                              blockSize: collapsedHeight,
                              '--quill-callout-stack-collapsed-height': `${collapsedHeight}px`,
                          } as React.CSSProperties)
                }
                {...props}
            >
                <button
                    ref={summaryToggle}
                    type="button"
                    aria-expanded={isExpanded}
                    className="sr-only"
                    onClick={() => toggleExpanded(!isExpanded)}
                >
                    {expandLabel(count)}
                </button>
                <div
                    data-peek={Math.min(count - 1, PEEK_DEPTH)}
                    data-indicator="none"
                    data-animate-in={animateIn || undefined}
                    className="quill-callout-stack"
                    onClick={(event) => {
                        if (!isExpanded && !(event.target as HTMLElement).closest(INTERACTIVE_SELECTOR)) {
                            toggleExpanded(true)
                        }
                    }}
                >
                    {items.map((item, i) => {
                        const depth = (i - front + count) % count
                        return (
                            <CalloutStackItem
                                key={item.key ?? i}
                                depth={depth}
                                interactive={isExpanded || depth === 0}
                                pendingFocus={pendingFocus}
                            >
                                {item}
                            </CalloutStackItem>
                        )
                    })}
                </div>
            </div>
        )
    }

    return (
        <div
            ref={setRefs}
            data-slot="callout-stack"
            data-peek={Math.min(count - 1, PEEK_DEPTH)}
            data-indicator={indicator}
            data-animate-in={animateIn || undefined}
            className={cn('quill-callout-stack', className)}
            style={{ '--quill-callout-stack-count': count } as React.CSSProperties}
            {...props}
        >
            {items.map((item, i) => {
                const depth = (i - front + count) % count
                return (
                    <CalloutStackItem
                        key={item.key ?? i}
                        depth={depth}
                        interactive={depth === 0}
                        pendingFocus={pendingFocus}
                    >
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
    interactive,
    pendingFocus,
    children,
}: {
    depth: number
    interactive: boolean
    pendingFocus: React.MutableRefObject<string | null>
    children: React.ReactNode
}): React.ReactElement {
    const ref = React.useRef<HTMLDivElement>(null)
    const isFront = depth === 0

    React.useLayoutEffect(() => {
        // Set `inert` on the element: React 18 drops a boolean `inert` prop and React 19 drops an empty string.
        ref.current?.toggleAttribute('inert', !interactive)
        // The buttons belong to the front callout, so a click remounts them here. Focus can land only once `inert` is off.
        if (isFront && pendingFocus.current) {
            ref.current?.querySelector<HTMLElement>(`[data-slot='callout-stack-nav'] ${pendingFocus.current}`)?.focus()
            pendingFocus.current = null
        }
    }, [isFront, interactive, pendingFocus])

    return (
        <div
            ref={ref}
            data-slot="callout-stack-item"
            data-depth={depth > PEEK_DEPTH ? 'rest' : depth}
            aria-hidden={interactive ? undefined : true}
            className="quill-callout-stack__item"
            style={{ '--quill-callout-stack-depth': depth } as React.CSSProperties}
        >
            {children}
        </div>
    )
}

export { CalloutStack, type CalloutStackProps }
