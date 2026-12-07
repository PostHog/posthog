import './hogChat.scss'
import './hogResources.scss'
import './hogsWorkspace.scss'

import { Skeleton } from '@posthog/quill'

import { HogFileTreeSkeleton } from './HogFileTreeSkeleton'
import { HogListSkeleton } from './HogListSkeleton'
import type { HogSection } from './hogSections'
import { HogSectionSkeleton, type HogSkeletonShape } from './HogSectionSkeleton'
import { HogTranscriptSkeleton } from './HogTranscriptSkeleton'

const shapes: Partial<Record<HogSection, HogSkeletonShape>> = {
    needs: 'needs',
    inbox: 'inbox',
    facts: 'facts',
    rules: 'rules',
    sources: 'sources',
    mission: 'mission',
    routines: 'routines',
}

function FilePreviewSkeleton(): JSX.Element {
    return (
        <div className="HogsFiles">
            <div className="HogsFiles__layout">
                <nav className="HogsFiles__tree">
                    <HogFileTreeSkeleton />
                </nav>
                <section className="HogsFiles__preview">
                    <header className="HogsFiles__previewHead">
                        <Skeleton className="HogsDeskSkeleton__name" />
                    </header>
                    <div className="HogsFiles__previewBody">
                        <HogSectionSkeleton shape="file" label="Loading file" />
                    </div>
                    <div className="HogsSectionComposer HogsChatComposer">
                        <Skeleton className="HogsDeskSkeleton__composer" />
                    </div>
                </section>
            </div>
        </div>
    )
}

function PageSkeleton({ section, item }: { section: Exclude<HogSection, 'chat'>; item?: string }): JSX.Element {
    const creating = section === 'routines' && item === 'new'
    const taskOpen = (section === 'tasks' || section === 'needs') && !!item
    const filePreview = section === 'files' && !!item && !item.endsWith('/')
    const composer = ((section !== 'needs' && section !== 'tasks') || !!item) && !creating && !filePreview
    const shape = shapes[section]
    return (
        <>
            <div className="HogsDesk__page">
                {creating ? (
                    <HogSectionSkeleton shape="form" label="Loading form" />
                ) : taskOpen ? (
                    <HogTranscriptSkeleton label="Loading task" />
                ) : filePreview ? (
                    <FilePreviewSkeleton />
                ) : section === 'files' ? (
                    <HogFileTreeSkeleton />
                ) : section === 'routines' && item ? (
                    <HogSectionSkeleton shape="routine" label="Loading routine" />
                ) : shape ? (
                    <HogSectionSkeleton shape={shape} label="Loading section" />
                ) : (
                    <HogListSkeleton label="Loading section" />
                )}
            </div>
            {composer && (
                <div className="HogsDesk__composer">
                    <div className="HogsSectionComposer HogsChatComposer">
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
