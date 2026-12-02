import { ReactNode } from 'react'

import { HomeSectionPlaceholder } from './HomeSectionPlaceholder'

export interface HomeLayoutProps {
    filters: ReactNode
    dashboardLink: ReactNode
    tiles: ReactNode
    showComparison: boolean
    instrumentation: ReactNode
    expensivePeople: ReactNode
    toReview: ReactNode
}

export function HomeLayout({
    filters,
    dashboardLink,
    tiles,
    showComparison,
    instrumentation,
    expensivePeople,
    toReview,
}: HomeLayoutProps): JSX.Element {
    return (
        <div className="@container flex min-w-0 flex-col gap-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
                {filters}
                <div className="flex flex-wrap items-center gap-2">
                    {showComparison && (
                        <span className="text-xs text-secondary">Compared with the previous period</span>
                    )}
                    {dashboardLink}
                </div>
            </div>
            {tiles}
            {instrumentation}
            {toReview}
            <HomeSectionPlaceholder section="evals" title="Evals to inspect" />
            <div className="grid grid-cols-1 gap-4 @3xl:grid-cols-2">
                <HomeSectionPlaceholder section="topics" title="Top topics" />
                {expensivePeople}
            </div>
        </div>
    )
}
