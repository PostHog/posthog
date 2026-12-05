import './hogWork.scss'

import { Skeleton } from '@posthog/quill'

export type HogSkeletonShape =
    | 'needs'
    | 'inbox'
    | 'facts'
    | 'rules'
    | 'sources'
    | 'mission'
    | 'routines'
    | 'routine'
    | 'home'
    | 'hogs'
    | 'form'
    | 'file'

function Rows({ count, lead }: { count: number; lead?: 'icon' | 'tile' | 'avatar' }): JSX.Element {
    return (
        <div className="HogsSectionSkeleton__rows">
            {Array.from({ length: count }, (_, index) => (
                <div key={index} className="HogsSectionSkeleton__row">
                    {lead && <Skeleton className={`HogsSectionSkeleton__${lead}`} />}
                    <span className="HogsSectionSkeleton__lines">
                        <Skeleton className="HogsSectionSkeleton__title" />
                        <Skeleton className="HogsSectionSkeleton__line" />
                    </span>
                    {lead !== 'tile' && <Skeleton className="HogsSectionSkeleton__meta" />}
                </div>
            ))}
        </div>
    )
}

function Label(): JSX.Element {
    return <Skeleton className="HogsSectionSkeleton__label" />
}

function Intro(): JSX.Element {
    return <Skeleton className="HogsSectionSkeleton__intro" />
}

function Body({ shape }: { shape: HogSkeletonShape }): JSX.Element {
    switch (shape) {
        case 'needs':
            return (
                <>
                    <Label />
                    <Rows count={4} lead="icon" />
                </>
            )
        case 'inbox':
            return <Rows count={5} lead="icon" />
        case 'facts':
            return <Rows count={4} />
        case 'rules':
            return (
                <>
                    <Intro />
                    <Rows count={3} />
                </>
            )
        case 'sources':
            return (
                <>
                    <Intro />
                    <Skeleton className="HogsSectionSkeleton__search" />
                    <div className="HogsSectionSkeleton__chips">
                        <Skeleton />
                        <Skeleton />
                        <Skeleton />
                    </div>
                    <Rows count={3} lead="icon" />
                </>
            )
        case 'mission':
            return (
                <>
                    <Label />
                    <Skeleton className="HogsSectionSkeleton__text" />
                    <Skeleton className="HogsSectionSkeleton__text HogsSectionSkeleton__text--short" />
                    <div className="HogsSectionSkeleton__gap" />
                    <Label />
                    <Rows count={2} />
                </>
            )
        case 'routines':
            return <Rows count={4} lead="tile" />
        case 'routine':
            return (
                <>
                    <Skeleton className="HogsSectionSkeleton__text HogsSectionSkeleton__text--short" />
                    <Skeleton className="HogsSectionSkeleton__line" />
                    <div className="HogsSectionSkeleton__gap" />
                    <Label />
                    <div className="HogsSectionSkeleton__steps">
                        {Array.from({ length: 4 }, (_, index) => (
                            <div key={index} className="HogsSectionSkeleton__step">
                                <Skeleton className="HogsSectionSkeleton__number" />
                                <Skeleton className="HogsSectionSkeleton__line" />
                            </div>
                        ))}
                    </div>
                </>
            )
        case 'home':
            return (
                <>
                    {Array.from({ length: 2 }, (_, index) => (
                        <div key={index} className="HogsSectionSkeleton__group">
                            <span className="HogsSectionSkeleton__groupHead">
                                <Skeleton className="HogsSectionSkeleton__avatar" />
                                <Label />
                            </span>
                            <Rows count={index ? 2 : 3} lead="icon" />
                        </div>
                    ))}
                </>
            )
        case 'hogs':
            return <Rows count={6} lead="avatar" />
        case 'file':
            return (
                <div className="HogsSectionSkeleton__code">
                    {Array.from({ length: 9 }, (_, index) => (
                        <Skeleton key={index} />
                    ))}
                </div>
            )
        case 'form':
            return (
                <>
                    <Intro />
                    <Skeleton className="HogsSectionSkeleton__composer" />
                </>
            )
    }
}

export function HogSectionSkeleton({ shape, label }: { shape: HogSkeletonShape; label: string }): JSX.Element {
    return (
        <div className="HogsSectionSkeleton" data-shape={shape} role="status" aria-label={label}>
            <Body shape={shape} />
        </div>
    )
}
