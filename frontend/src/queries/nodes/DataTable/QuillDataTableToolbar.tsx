import { cn } from '@posthog/quill'

/** One row of the quill query table's toolbar: its left controls, then its right controls pushed to the end. */
export function QuillDataTableToolbar({
    left,
    right,
    className,
}: {
    left: React.ReactNode[]
    right: React.ReactNode[]
    className?: string
}): JSX.Element | null {
    if (left.length === 0 && right.length === 0) {
        return null
    }
    return (
        <div className={cn('flex flex-wrap items-center gap-2', className)}>
            {left}
            {left.length > 0 && right.length > 0 ? <div className="flex-1" /> : null}
            {right}
        </div>
    )
}
