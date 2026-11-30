import { Skeleton, cn } from '@posthog/quill'

const ROW_WIDTHS = ['w-3/5', 'w-4/5', 'w-2/5', 'w-3/4', 'w-1/2'] as const

/** What a rail pane shows while its sidebar code loads: rows shaped like the list that replaces them. */
export function TodayPaneSkeleton(): JSX.Element {
    return (
        <div role="status" aria-label="Loading" className="flex flex-col gap-px p-2">
            {ROW_WIDTHS.map((width) => (
                <div key={width} aria-hidden className="TodayPaneSkeleton__row flex h-7 items-center gap-2 px-2">
                    <Skeleton className="size-3.5 shrink-0 rounded-sm" />
                    <Skeleton className={cn('h-2.5', width)} />
                </div>
            ))}
        </div>
    )
}
