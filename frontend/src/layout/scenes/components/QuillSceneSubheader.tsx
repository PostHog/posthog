import { ReactNode, useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'

import { IconChevronLeft, IconChevronRight, IconEllipsis } from '@posthog/icons'
import { Button, Popover, PopoverContent, PopoverTrigger, Tabs, TabsList, TabsTrigger, Text, cn } from '@posthog/quill'

export interface QuillSceneSubheaderTab<T extends string> {
    key: T
    label: ReactNode
    /** The tab-level descriptor: one sentence on what the tab shows, for a tab whose label does not say it. */
    description?: ReactNode
}

export interface QuillSceneSubheaderProps<T extends string> {
    tabs?: QuillSceneSubheaderTab<T>[]
    activeKey?: T
    onChange?: (key: T) => void
    actions?: ReactNode
}

// The ⋯ trigger (24px) plus the row's 4px gap, reserved before deciding which actions fit.
const MORE_BUTTON_SPACE = 28

function isDivider(element: HTMLElement): boolean {
    return element.tagName === 'SPAN' && element.getAttribute('aria-hidden') === 'true'
}

export function QuillSceneSubheader<T extends string>({
    tabs,
    activeKey,
    onChange,
    actions,
}: QuillSceneSubheaderProps<T>): JSX.Element | null {
    const scroller = useRef<HTMLDivElement | null>(null)
    const actionsArea = useRef<HTMLDivElement | null>(null)
    const measureCopy = useRef<HTMLDivElement | null>(null)
    const scope = useId()
    const [canScroll, setCanScroll] = useState({ back: false, forward: false })
    // How many actions show in the row. The rest are in the ⋯ popover. Null means all of them fit.
    const [fitCount, setFitCount] = useState<number | null>(null)
    const [moreOpen, setMoreOpen] = useState(false)

    const measureTabs = useCallback((): void => {
        const el = scroller.current
        if (!el) {
            return
        }
        setCanScroll({
            back: el.scrollLeft > 0,
            forward: el.scrollLeft + el.clientWidth < el.scrollWidth - 1,
        })
    }, [])

    useEffect(() => {
        const el = scroller.current
        if (!el) {
            return
        }
        measureTabs()
        const observer = new ResizeObserver(measureTabs)
        observer.observe(el)
        return () => observer.disconnect()
    }, [measureTabs, tabs?.length])

    useEffect(() => {
        const el = scroller.current?.querySelector<HTMLElement>(`[data-attr="scene-tab-${activeKey}"]`)
        el?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
    }, [activeKey])

    // The actions arrive as one rendered node, so which ones fit is measured on an invisible copy of them. The visible
    // row is hidden by CSS rules, never by touching its elements, so hiding items cannot change what gets measured.
    const measureActions = useCallback((): void => {
        const area = actionsArea.current
        const copy = measureCopy.current
        if (!area || !copy) {
            return
        }
        const styles = getComputedStyle(area)
        const room = area.clientWidth - parseFloat(styles.paddingLeft) - parseFloat(styles.paddingRight)
        const items = [...copy.children] as HTMLElement[]
        const gap = parseFloat(getComputedStyle(copy).columnGap) || 0
        const widths = items.map((item) => item.getBoundingClientRect().width)
        const total = widths.reduce((sum, width) => sum + width, 0) + gap * Math.max(items.length - 1, 0)
        if (total <= room + 1) {
            setFitCount(null)
            return
        }
        let used = MORE_BUTTON_SPACE
        let count = 0
        for (const width of widths) {
            used += width + (count > 0 ? gap : 0)
            if (used > room) {
                break
            }
            count++
        }
        // A divider right before the ⋯ button separates nothing, so it goes with the hidden items.
        while (count > 0 && isDivider(items[count - 1])) {
            count--
        }
        setFitCount(count)
    }, [])

    useLayoutEffect(() => {
        const area = actionsArea.current
        const copy = measureCopy.current
        if (!area || !copy) {
            return
        }
        measureActions()
        // The area resizes with the row. The copy resizes only when the actions or their font change.
        const observer = new ResizeObserver(measureActions)
        observer.observe(area)
        observer.observe(copy)
        return () => observer.disconnect()
    }, [measureActions, actions])

    const leadingDivider =
        fitCount !== null &&
        !!measureCopy.current?.children[fitCount] &&
        isDivider(measureCopy.current.children[fitCount] as HTMLElement)
    const measuredRules =
        fitCount === null
            ? ''
            : [
                  `[data-row2-actions="${scope}"] > :nth-child(n+${fitCount + 1}) { display: none !important; }`,
                  fitCount > 0
                      ? `[data-row2-overflow="${scope}"] > :nth-child(-n+${fitCount}) { display: none !important; }`
                      : '',
                  leadingDivider
                      ? `[data-row2-overflow="${scope}"] > :nth-child(${fitCount + 1}) { display: none !important; }`
                      : '',
              ].join('\n')
    // Quill sets display with important utilities in the `utilities` layer. Important rules in an earlier layer win, so
    // these sit in `base`.
    const layeredOverflowRules = measuredRules ? `@layer base {\n${measuredRules}\n}` : ''

    const scrollBy = (direction: 1 | -1): void => {
        scroller.current?.scrollBy({ left: direction * scroller.current.clientWidth * 0.6, behavior: 'smooth' })
    }

    if (!tabs?.length && !actions) {
        return null
    }

    const tabDescription = tabs?.find((tab) => tab.key === activeKey)?.description

    return (
        <>
            <div
                data-quill
                // The title section reads this to drop row 1's own divider where the header does not stick.
                data-scene-row2
                className="-mx-4 -mt-4 flex min-h-9.5 shrink-0 items-center gap-x-3 border-b border-[var(--border)] px-4"
            >
                {tabs?.length ? (
                    <div className="flex min-w-0 items-center">
                        {canScroll.back && (
                            <Button size="icon-sm" aria-label="Scroll tabs back" onClick={() => scrollBy(-1)}>
                                <IconChevronLeft />
                            </Button>
                        )}
                        <div
                            ref={scroller}
                            onScroll={measureTabs}
                            className="min-w-0 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
                        >
                            <Tabs value={activeKey} onValueChange={(value) => onChange?.(value as T)}>
                                <TabsList variant="line" className="h-9.5">
                                    {tabs.map((tab) => (
                                        <TabsTrigger key={tab.key} value={tab.key} data-attr={`scene-tab-${tab.key}`}>
                                            {tab.label}
                                        </TabsTrigger>
                                    ))}
                                </TabsList>
                            </Tabs>
                        </div>
                        {canScroll.forward && (
                            <Button size="icon-sm" aria-label="Scroll tabs forward" onClick={() => scrollBy(1)}>
                                <IconChevronRight />
                            </Button>
                        )}
                    </div>
                ) : null}
                {actions && (
                    <div
                        ref={actionsArea}
                        className={cn(
                            // The invisible copy shares a grid cell with the visible actions and sets the area's width to
                            // that of every action, so the width never depends on how many show. The area does not
                            // shrink, so the tabs get all the room it leaves, and its cap keeps at least 70% for them.
                            'relative ml-auto grid min-w-0 shrink-0 grid-cols-[minmax(0,1fr)_auto] items-center py-1.5 [overflow-x:clip]',
                            tabs?.length ? 'max-w-[30%]' : 'max-w-full'
                        )}
                    >
                        {layeredOverflowRules && <style>{layeredOverflowRules}</style>}
                        <div
                            ref={measureCopy}
                            aria-hidden
                            className="pointer-events-none invisible col-start-1 row-start-1 flex w-max flex-nowrap items-center gap-1 whitespace-nowrap [&>*]:shrink-0"
                        >
                            {actions}
                        </div>
                        <div
                            data-row2-actions={scope}
                            className="col-start-1 row-start-1 flex min-w-0 flex-nowrap items-center justify-self-end gap-1 [&>*]:shrink-0"
                        >
                            {actions}
                        </div>
                        <span className={cn('col-start-2 row-start-1 shrink-0', fitCount === null ? 'hidden' : 'flex')}>
                            <Popover open={moreOpen} onOpenChange={setMoreOpen}>
                                <PopoverTrigger
                                    render={
                                        <Button
                                            variant="outline"
                                            size="icon-sm"
                                            aria-label="More actions"
                                            className="ms-1 shrink-0"
                                            data-attr="scene-subheader-more-actions"
                                        />
                                    }
                                >
                                    <IconEllipsis />
                                </PopoverTrigger>
                                <PopoverContent align="end" className="w-auto p-1">
                                    <div
                                        data-row2-overflow={scope}
                                        className="flex flex-col items-stretch gap-1 [&>*]:w-full [&>*]:justify-start [&>span[aria-hidden]]:mx-0 [&>span[aria-hidden]]:my-0.5 [&>span[aria-hidden]]:h-px"
                                    >
                                        {actions}
                                    </div>
                                </PopoverContent>
                            </Popover>
                        </span>
                    </div>
                )}
            </div>
            {tabDescription && (
                // The app's base styles give a paragraph a bottom margin, which would double the gap above the body.
                <Text data-quill size="sm" variant="muted" data-attr="scene-tab-descriptor" className="mb-0">
                    {tabDescription}
                </Text>
            )}
        </>
    )
}
