import { useEffect, useRef, useState } from 'react'

import { cn } from '@posthog/quill'

import { sparklineGeometry } from './briefing-format'

export function Sparkline({ series, className }: { series: number[]; className?: string }): JSX.Element {
    const boxRef = useRef<HTMLDivElement>(null)
    const [size, setSize] = useState({ width: 0, height: 0 })

    useEffect(() => {
        const box = boxRef.current
        if (!box) {
            return
        }
        const observer = new ResizeObserver(([entry]) => {
            if (entry) {
                setSize({ width: entry.contentRect.width, height: entry.contentRect.height })
            }
        })
        observer.observe(box)
        return () => observer.disconnect()
    }, [])

    const geometry = sparklineGeometry(series, size.width, size.height)

    return (
        <div
            ref={boxRef}
            aria-hidden
            className={cn(
                'h-8 w-full text-(--data-color-1) dark:text-[color-mix(in_oklab,var(--data-color-1)_70%,var(--foreground))]',
                className
            )}
        >
            {geometry ? (
                <svg width={size.width} height={size.height} className="block overflow-visible">
                    <path
                        d={geometry.area}
                        className="fill-current opacity-10 transition-opacity dark:opacity-15 duration-700 starting:opacity-0 motion-reduce:transition-none"
                    />
                    <path
                        d={geometry.line}
                        pathLength={1}
                        fill="none"
                        stroke="currentColor"
                        strokeWidth={1.5}
                        strokeLinecap="round"
                        strokeLinejoin="round"
                        className="[stroke-dasharray:1] [stroke-dashoffset:0] transition-[stroke-dashoffset] duration-700 ease-out starting:[stroke-dashoffset:1] motion-reduce:transition-none"
                    />
                    <circle
                        cx={geometry.end.x}
                        cy={geometry.end.y}
                        r={2.5}
                        className="fill-current transition-opacity delay-500 duration-200 starting:opacity-0 motion-reduce:transition-none motion-reduce:delay-0"
                    />
                </svg>
            ) : null}
        </div>
    )
}
