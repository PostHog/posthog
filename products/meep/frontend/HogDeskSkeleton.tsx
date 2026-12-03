import './meepWorkspace.scss'

import { Skeleton } from '@posthog/quill'

export function HogDeskSkeleton(): JSX.Element {
    return (
        <div className="MeepDesk MeepDeskSkeleton" role="status" aria-label="Loading Hog">
            <div className="MeepDesk__primary">
                <header className="MeepDesk__bar">
                    <Skeleton className="MeepDeskSkeleton__portrait" />
                    <Skeleton className="MeepDeskSkeleton__name" />
                </header>
                <div className="MeepDeskSkeleton__thread">
                    <Skeleton className="MeepDeskSkeleton__bubble" />
                    <Skeleton className="MeepDeskSkeleton__text" />
                    <Skeleton className="MeepDeskSkeleton__text MeepDeskSkeleton__text--short" />
                    <Skeleton className="MeepDeskSkeleton__text" />
                    <Skeleton className="MeepDeskSkeleton__composer" />
                </div>
            </div>
            <aside className="MeepOverview">
                <header>
                    <Skeleton className="MeepDeskSkeleton__name" />
                </header>
                <div className="MeepDeskSkeleton__overview">
                    {Array.from({ length: 9 }, (_, index) => (
                        <Skeleton key={index} className="MeepDeskSkeleton__item" />
                    ))}
                </div>
            </aside>
        </div>
    )
}
