import { ReactNode } from 'react'

import { Link } from '@posthog/lemon-ui'

export interface HomeSectionProps {
    title: string
    /** Sits beside the title, and wraps below it when the section is too narrow for both. */
    headerContent?: ReactNode
    viewAllHref: string
    viewAllDataAttr: string
    'data-attr': string
    children: ReactNode
}

export function HomeSection({
    title,
    headerContent,
    viewAllHref,
    viewAllDataAttr,
    'data-attr': dataAttr,
    children,
}: HomeSectionProps): JSX.Element {
    return (
        <section
            className="@container flex min-w-0 flex-col gap-3 rounded border bg-surface-primary p-3"
            data-attr={dataAttr}
        >
            <div className="flex items-start justify-between gap-2">
                <div className="flex min-w-0 flex-wrap items-baseline gap-x-2">
                    <h3 className="m-0 text-sm leading-7 font-semibold">{title}</h3>
                    {headerContent}
                </div>
                <Link to={viewAllHref} subtle className="shrink-0 text-xs leading-7" data-attr={viewAllDataAttr}>
                    View all
                </Link>
            </div>
            {children}
        </section>
    )
}
