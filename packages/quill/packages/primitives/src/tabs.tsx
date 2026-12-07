import './tabs.css'

import { Tabs as TabsPrimitive } from '@base-ui/react/tabs'
import { cva, type VariantProps } from 'class-variance-authority'
import { ChevronLeftIcon, ChevronRightIcon } from 'lucide-react'
import * as React from 'react'

import { Button } from './button'
import { cn } from './lib/utils'

const Tabs = React.forwardRef<React.ComponentRef<typeof TabsPrimitive.Root>, TabsPrimitive.Root.Props>(function Tabs(
    { className, orientation = 'horizontal', ...props },
    ref
) {
    return (
        <TabsPrimitive.Root
            ref={ref}
            data-slot="tabs"
            data-orientation={orientation}
            className={cn('group/tabs flex gap-2 data-[orientation=horizontal]:flex-col', className)}
            {...props}
        />
    )
})

const tabsListVariants = cva(
    'quill-tabs__list group/tabs-list inline-flex w-fit items-center justify-center relative',
    {
        variants: {
            variant: {
                default: 'quill-tabs__list--variant-default',
                line: 'quill-tabs__list--variant-line',
            },
        },
        defaultVariants: {
            variant: 'default',
        },
    }
)

const tabsIndicatorVariants = cva('quill-tabs__indicator', {
    variants: {
        variant: {
            default: 'quill-tabs__indicator--variant-default',
            line: 'quill-tabs__indicator--variant-line',
        },
    },
    defaultVariants: {
        variant: 'default',
    },
})

const TabsList = React.forwardRef<
    React.ComponentRef<typeof TabsPrimitive.List>,
    TabsPrimitive.List.Props & VariantProps<typeof tabsListVariants>
>(function TabsList({ className, variant = 'default', ...props }, ref) {
    return (
        <TabsPrimitive.List
            ref={ref}
            data-quill
            data-slot="tabs-list"
            data-variant={variant}
            className={cn(tabsListVariants({ variant }), className)}
            {...props}
        >
            {props.children}
            <TabsPrimitive.Indicator className={tabsIndicatorVariants({ variant })} />
        </TabsPrimitive.List>
    )
})

const TabsScroller = React.forwardRef<HTMLDivElement, React.ComponentProps<'div'>>(function TabsScroller(
    { className, children, ...props },
    ref
) {
    const viewportRef = React.useRef<HTMLDivElement>(null)
    const [edges, setEdges] = React.useState({ start: false, end: false })

    // CSS cannot tell whether a scroll container has more content past an edge, so this measures it. In a
    // right-to-left page `scrollLeft` counts down from 0, so the distance from the start is its absolute value.
    const measure = React.useCallback((): void => {
        const viewport = viewportRef.current
        if (!viewport) {
            return
        }
        const fromStart = Math.abs(viewport.scrollLeft)
        const next = { start: fromStart > 0, end: fromStart + viewport.clientWidth < viewport.scrollWidth - 1 }
        setEdges((current) => (current.start === next.start && current.end === next.end ? current : next))
    }, [])

    React.useLayoutEffect(() => {
        const viewport = viewportRef.current
        if (!viewport) {
            return
        }
        const revealSelected = (): void => {
            viewport
                .querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')
                ?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
        }
        measure()
        revealSelected()
        const resizeObserver = new ResizeObserver(measure)
        resizeObserver.observe(viewport)
        if (viewport.firstElementChild) {
            resizeObserver.observe(viewport.firstElementChild)
        }
        const selectionObserver = new MutationObserver(revealSelected)
        selectionObserver.observe(viewport, { subtree: true, attributeFilter: ['aria-selected'] })
        return () => {
            resizeObserver.disconnect()
            selectionObserver.disconnect()
        }
    }, [measure])

    const scrollBy = (towardEnd: boolean): void => {
        const viewport = viewportRef.current
        if (!viewport) {
            return
        }
        const rtl = getComputedStyle(viewport).direction === 'rtl'
        const distance = viewport.clientWidth * 0.6 * (towardEnd ? 1 : -1) * (rtl ? -1 : 1)
        viewport.scrollBy({ left: distance, behavior: 'smooth' })
    }

    return (
        <div ref={ref} data-slot="tabs-scroller" className={cn('flex min-w-0 items-center', className)} {...props}>
            {edges.start && (
                <Button size="icon-sm" aria-label="Scroll tabs back" onClick={() => scrollBy(false)}>
                    <ChevronLeftIcon className="rtl:rotate-180" />
                </Button>
            )}
            <div
                ref={viewportRef}
                onScroll={measure}
                className="min-w-0 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
            >
                {children}
            </div>
            {edges.end && (
                <Button size="icon-sm" aria-label="Scroll tabs forward" onClick={() => scrollBy(true)}>
                    <ChevronRightIcon className="rtl:rotate-180" />
                </Button>
            )}
        </div>
    )
})

const TabsTrigger = React.forwardRef<React.ComponentRef<typeof TabsPrimitive.Tab>, TabsPrimitive.Tab.Props>(
    function TabsTrigger({ className, ...props }, ref) {
        return (
            <TabsPrimitive.Tab
                ref={ref}
                data-slot="tabs-trigger"
                className={cn(
                    'quill-tabs__trigger inline-flex items-center justify-center gap-1.5 whitespace-nowrap',
                    className
                )}
                {...props}
                render={(props) => <Button {...props} />}
            />
        )
    }
)

const TabsContent = React.forwardRef<React.ComponentRef<typeof TabsPrimitive.Panel>, TabsPrimitive.Panel.Props>(
    function TabsContent({ className, ...props }, ref) {
        return (
            <TabsPrimitive.Panel
                ref={ref}
                data-slot="tabs-content"
                className={cn('quill-tabs__panel', className)}
                {...props}
            />
        )
    }
)

export { Tabs, TabsList, TabsScroller, TabsTrigger, TabsContent, tabsListVariants }
