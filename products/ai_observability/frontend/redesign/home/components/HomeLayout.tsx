import { ReactNode } from 'react'

export interface HomeLayoutProps {
    filters: ReactNode
    dashboardLink: ReactNode
    tiles: ReactNode
    showComparison: boolean
    instrumentation: ReactNode
    topics: ReactNode
    expensivePeople: ReactNode
    toReview: ReactNode
    evals: ReactNode
}

export function HomeLayout({
    filters,
    dashboardLink,
    tiles,
    showComparison,
    instrumentation,
    topics,
    expensivePeople,
    toReview,
    evals,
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
            {evals}
            <div className="grid grid-cols-1 gap-4 @3xl:grid-cols-2">
                {topics}
                {expensivePeople}
            </div>
        </div>
    )
}
