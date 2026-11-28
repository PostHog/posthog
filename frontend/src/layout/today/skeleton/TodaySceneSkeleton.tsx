import { TODAY_SKELETON, useTodaySkeletonPhase } from './todaySkeleton'

const ROW_WIDTHS = ['w-1/3', 'w-1/4', 'w-2/5', 'w-1/5', 'w-1/3', 'w-1/4']

export interface TodaySceneSkeletonProps {
    /** No-header scenes vary too much to sketch, so the placeholder leaves the page empty. */
    header?: boolean
    padded?: boolean
}

export function TodaySceneSkeleton({ header = true, padded = true }: TodaySceneSkeletonProps): JSX.Element {
    const phase = useTodaySkeletonPhase()
    return (
        // eslint-disable-next-line react/forbid-dom-props
        <div data-quill aria-hidden className="flex flex-col" style={phase}>
            {header && (
                <div
                    className={`flex h-10.5 shrink-0 items-center gap-2 border-b border-[var(--border)] px-4 ${
                        padded ? '-mx-4 -mt-4' : ''
                    }`}
                >
                    <div className={`${TODAY_SKELETON} h-3 w-20`} />
                    <span className="text-muted-foreground opacity-50">/</span>
                    <div className={`${TODAY_SKELETON} size-4 rounded-sm`} />
                    <div className={`${TODAY_SKELETON} h-4 w-40`} />
                    <div className="ml-auto flex items-center gap-1.5">
                        <div className={`${TODAY_SKELETON} h-6 w-16`} />
                        <div className={`${TODAY_SKELETON} size-6`} />
                    </div>
                </div>
            )}
            {header && (
                <div className={`flex flex-col gap-4 ${padded ? 'pt-4' : 'p-4'}`}>
                    <div className="flex items-center gap-2">
                        <div className={`${TODAY_SKELETON} h-7 w-48`} />
                        <div className={`${TODAY_SKELETON} h-7 w-28`} />
                    </div>
                    <div className="flex flex-col gap-3">
                        {ROW_WIDTHS.map((width, index) => (
                            <div key={index} className="flex h-6 items-center gap-3">
                                <div className={`${TODAY_SKELETON} size-4 shrink-0 rounded-sm`} />
                                <div className={`${TODAY_SKELETON} h-3 ${width}`} />
                            </div>
                        ))}
                    </div>
                </div>
            )}
        </div>
    )
}
