import { ReactNode, useCallback, useEffect, useRef, useState } from 'react'

import { IconChevronLeft, IconChevronRight } from '@posthog/icons'
import { Button, Tabs, TabsList, TabsTrigger } from '@posthog/quill'

export interface SceneHeaderTab<T extends string> {
    key: T
    label: ReactNode
}

export interface SceneHeaderTabsProps<T extends string> {
    tabs: SceneHeaderTab<T>[]
    activeKey?: T
    onChange?: (key: T) => void
}

export function SceneHeaderTabs<T extends string>({
    tabs,
    activeKey,
    onChange,
}: SceneHeaderTabsProps<T>): JSX.Element | null {
    const scroller = useRef<HTMLDivElement | null>(null)
    const [canScroll, setCanScroll] = useState({ back: false, forward: false })

    // Custom: CSS cannot tell whether a scroll container has more content past either edge.
    const measure = useCallback((): void => {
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
        measure()
        const observer = new ResizeObserver(measure)
        observer.observe(el)
        return () => observer.disconnect()
    }, [measure, tabs.length])

    useEffect(() => {
        const el = scroller.current?.querySelector<HTMLElement>(`[data-attr="scene-tab-${activeKey}"]`)
        el?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
    }, [activeKey])

    if (!tabs.length) {
        return null
    }

    const scrollBy = (direction: 1 | -1): void => {
        scroller.current?.scrollBy({ left: direction * scroller.current.clientWidth * 0.6, behavior: 'smooth' })
    }

    return (
        <div className="flex min-w-0 items-center">
            {canScroll.back && (
                <Button size="icon-sm" aria-label="Scroll tabs back" onClick={() => scrollBy(-1)}>
                    <IconChevronLeft />
                </Button>
            )}
            <div
                ref={scroller}
                onScroll={measure}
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
    )
}
