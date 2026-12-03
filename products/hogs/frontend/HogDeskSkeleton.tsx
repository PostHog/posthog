import './hogsWorkspace.scss'

import { Skeleton } from '@posthog/quill'

export function HogDeskSkeleton(): JSX.Element {
    return (
        <div className="HogsDesk HogsDeskSkeleton" role="status" aria-label="Loading Hog">
            <div className="HogsDesk__primary">
                <header className="HogsDesk__bar">
                    <Skeleton className="HogsDeskSkeleton__portrait" />
                    <Skeleton className="HogsDeskSkeleton__name" />
                </header>
                <div className="HogsDeskSkeleton__thread">
                    <Skeleton className="HogsDeskSkeleton__bubble" />
                    <Skeleton className="HogsDeskSkeleton__text" />
                    <Skeleton className="HogsDeskSkeleton__text HogsDeskSkeleton__text--short" />
                    <Skeleton className="HogsDeskSkeleton__text" />
                    <Skeleton className="HogsDeskSkeleton__composer" />
                </div>
            </div>
            <aside className="HogsOverview">
                <header>
                    <Skeleton className="HogsDeskSkeleton__name" />
                </header>
                <div className="HogsDeskSkeleton__overview">
                    {Array.from({ length: 9 }, (_, index) => (
                        <Skeleton key={index} className="HogsDeskSkeleton__item" />
                    ))}
                </div>
            </aside>
        </div>
    )
}
