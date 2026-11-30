/** What a drawer section shows when it has nothing to list yet. */
export function PlatformAlertDrawerEmptyState({
    title,
    children,
    action,
}: {
    title: string
    children: React.ReactNode
    action?: React.ReactNode
}): JSX.Element {
    return (
        <div className="flex flex-col items-start gap-1">
            <span className="font-semibold">{title}</span>
            <span className="text-secondary">{children}</span>
            {action ? <div className="mt-2">{action}</div> : null}
        </div>
    )
}
