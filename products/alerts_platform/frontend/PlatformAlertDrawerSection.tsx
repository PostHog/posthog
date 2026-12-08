/** One titled card in an alert drawer tab. */
export function PlatformAlertDrawerSection({
    title,
    actions,
    children,
}: {
    title: string
    actions?: React.ReactNode
    children: React.ReactNode
}): JSX.Element {
    return (
        <section className="rounded border border-primary bg-surface-primary">
            <div className="flex min-h-10 items-center gap-2 border-b border-primary px-3 py-1">
                <h4 className="m-0 flex-1 text-xs font-semibold uppercase text-secondary">{title}</h4>
                {actions}
            </div>
            <div className="p-3">{children}</div>
        </section>
    )
}
