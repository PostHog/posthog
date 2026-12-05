import './hogsWorkspace.scss'

import { Skeleton } from '@posthog/quill'

import { HogFileTreeSkeleton } from './HogFileTreeSkeleton'
import { HogListSkeleton } from './HogListSkeleton'
import type { HogSection } from './hogSections'
import { HogTranscriptSkeleton } from './HogTranscriptSkeleton'

function PageSkeleton({ section, item }: { section: Exclude<HogSection, 'chat'>; item?: string }): JSX.Element {
    const taskOpen = (section === 'tasks' || section === 'needs') && !!item && !item.startsWith('new')
    const composer = section !== 'needs' || !!item
    return (
        <>
            <div className="HogsDesk__page">
                {taskOpen ? (
                    <HogTranscriptSkeleton label="Loading task" />
                ) : section === 'files' ? (
                    <HogFileTreeSkeleton />
                ) : (
                    <HogListSkeleton label="Loading section" />
                )}
            </div>
            {composer && (
                <div className="HogsDesk__composer">
                    <div className="HogsSectionComposer">
                        <Skeleton className="HogsDeskSkeleton__composer" />
                    </div>
                </div>
            )}
        </>
    )
}

export function HogDeskSkeleton({ section = 'chat', item }: { section?: HogSection; item?: string }): JSX.Element {
    return (
        <div className="HogsDesk HogsDeskSkeleton" role="status" aria-label="Loading Hog">
            <div className="HogsDesk__primary">
                <header className="HogsDesk__bar">
                    <Skeleton className="HogsDeskSkeleton__portrait" />
                    <Skeleton className="HogsDeskSkeleton__name" />
                </header>
                {section === 'chat' ? (
                    <div className="HogsDeskSkeleton__thread">
                        <Skeleton className="HogsDeskSkeleton__bubble" />
                        <Skeleton className="HogsDeskSkeleton__text" />
                        <Skeleton className="HogsDeskSkeleton__text HogsDeskSkeleton__text--short" />
                        <Skeleton className="HogsDeskSkeleton__text" />
                        <Skeleton className="HogsDeskSkeleton__composer" />
                    </div>
                ) : (
                    <PageSkeleton section={section} item={item} />
                )}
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
