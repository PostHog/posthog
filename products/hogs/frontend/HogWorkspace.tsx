import './hogWork.scss'
import './hogsWorkspace.scss'

import { useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'

import { IconChevronRight, IconCopy, IconEllipsis, IconSidePanel } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { useEventListener } from 'lib/hooks/useEventListener'
import { useLocalStorage } from 'lib/hooks/useLocalStorage'
import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { urls } from 'scenes/urls'

import { ErrorBoundary } from '~/layout/ErrorBoundary/ErrorBoundary'
import { todayShellLogic } from '~/layout/today/todayShellLogic'
import { TodaySidebarBreadcrumb } from '~/layout/today/TodaySidebarBreadcrumb'

import { HogArchived } from './HogArchived'
import { HogConnectionNotice } from './HogConnectionNotice'
import { HogConversation } from './HogConversation'
import { HogDeskSkeleton } from './HogDeskSkeleton'
import { HogFacts } from './HogFacts'
import { HogFiles } from './HogFiles'
import { HogFloat } from './HogFloat'
import { HogKnowledge } from './HogKnowledge'
import { HogLoadError } from './HogLoadError'
import { HogOverview } from './HogOverview'
import { HogPortrait } from './HogPortrait'
import { HogRuleList } from './HogRuleList'
import { HogSectionComposer } from './HogSectionComposer'
import { HogSection, hogContext, hogUrl, sectionItems, sections } from './hogSections'
import { HogSettings } from './HogSettings'
import { hogsLogic } from './hogsLogic'
import { HogSources } from './HogSources'
import { HogBoard, HogInbox, HogNeeds } from './HogWork'
import { HogRoutines } from './HogWorkRoutines'
import { selectedReviewThread } from './hogWorkState'
import { HogSlotsContext } from './useHogHeaderActions'

const panels = {
    chat: HogConversation,
    files: HogFiles,
    sources: HogSources,
    tasks: HogBoard,
    needs: HogNeeds,
    inbox: HogInbox,
    routines: HogRoutines,
}

export function HogWorkspace({
    project,
    hog,
    section,
    item,
}: {
    project: number
    hog: string
    section: HogSection
    item?: string
}): JSX.Element {
    const { hogs, archivedHogs, error } = useValues(hogsLogic({ project }))
    const { sidebarBreadcrumbShown } = useValues(todayShellLogic)
    const [overview, setOverview] = useLocalStorage('hogs.overview', true)
    const [overlay, setOverlay] = useState(false)
    const [settings, setSettings] = useState(false)
    const [headerSlot, setHeaderSlot] = useState<HTMLElement | null>(null)
    const [composerSlot, setComposerSlot] = useState<HTMLElement | null>(null)
    const slots = useMemo(() => ({ header: headerSlot, composer: composerSlot }), [headerSlot, composerSlot])
    const desk = useRef<HTMLDivElement>(null)
    const page = useRef<HTMLDivElement>(null)
    useLayoutEffect(() => {
        if (section !== 'chat') {
            page.current?.scrollTo(0, 0)
        }
    }, [section, item])
    const overviewToggle = useRef<HTMLButtonElement>(null)
    const settingsButton = useRef<HTMLButtonElement>(null)
    const focusToggle = useRef(false)
    useEffect(() => {
        if (overlay) {
            desk.current
                ?.querySelector<HTMLElement>('.HogsOverview [aria-current="page"], .HogsOverview nav a')
                ?.focus()
        } else if (focusToggle.current) {
            focusToggle.current = false
            overviewToggle.current?.focus()
        }
    }, [overlay, overview])
    const toggleOverview = (): void => {
        if ((desk.current?.clientWidth ?? 0) <= 780) {
            setOverlay(!overlay)
        } else {
            setOverview(!overview)
            setOverlay(false)
        }
    }
    useEventListener('keydown', (event) => {
        if (settings || event.defaultPrevented) {
            return
        }
        if (event.key === 'Escape' && overlay) {
            event.preventDefault()
            focusToggle.current = true
            setOverlay(false)
        }
        if (event.key.toLowerCase() === 'o' && event.ctrlKey && event.metaKey) {
            event.preventDefault()
            toggleOverview()
        }
    })
    if (!hogs) {
        return error ? <HogLoadError project={project} /> : <HogDeskSkeleton section={section} item={item} />
    }
    const snapshot = hogs[hog] ?? archivedHogs[hog]
    if (!snapshot) {
        return (
            <section className="HogsWorkZero">
                <HogFloat size={112} />
                <h3>This Hog is not available</h3>
                <p>It may have been deleted, or it belongs to another project.</p>
                <Button variant="outline" nativeButton={false} render={<LinkPrimitive to={urls.hogs()} />}>
                    All Hogs
                </Button>
            </section>
        )
    }
    const context = hogContext(snapshot)
    const name = context.topic.name
    const props = { project, hog, item, onItem: (id: string | null) => router.actions.push(hogUrl(hog, section, id)) }
    const Panel = section in panels ? panels[section as keyof typeof panels] : null
    const selectedTask =
        item && (section === 'tasks' || section === 'needs')
            ? context.tasks?.find((task) => task.id === item)
            : undefined
    const creating = (section === 'tasks' || section === 'routines') && (item === 'new' || item === 'new-running')
    const parentTask = selectedTask?.parent ? context.tasks?.find((task) => task.id === selectedTask.parent) : undefined
    const detailTitle =
        item && section !== 'chat' && section !== 'facts' && section !== 'sources' && section !== 'mission'
            ? section === 'files'
                ? item.split('/').at(-1)
                : creating
                  ? section === 'tasks'
                      ? 'New task'
                      : 'New routine'
                  : (selectedTask?.title ??
                    sectionItems(context, section).find((row) => row.id === item)?.label ??
                    (section === 'needs' ? selectedReviewThread(context, item)?.subject : undefined))
            : null
    return (
        <div ref={desk} className="HogsDesk" data-overview={overview} data-overlay={overlay}>
            <div className="HogsDesk__primary">
                <header className="HogsDesk__bar">
                    {sidebarBreadcrumbShown && <TodaySidebarBreadcrumb />}
                    <Link to={hogUrl(hog)} className="HogsDesk__crumb">
                        <HogPortrait topic={context.topic} size={24} />
                        <span>{name}</span>
                    </Link>
                    {section !== 'chat' && (
                        <>
                            <IconChevronRight />
                            <Link to={hogUrl(hog, section)}>{sections[section]}</Link>
                        </>
                    )}
                    {parentTask && (
                        <>
                            <IconChevronRight />
                            <Link
                                className="HogsDesk__parent"
                                to={hogUrl(hog, 'tasks', parentTask.id)}
                                title={parentTask.title}
                            >
                                {parentTask.title}
                            </Link>
                        </>
                    )}
                    {detailTitle && (
                        <>
                            <IconChevronRight />
                            <span className="HogsDesk__detail" title={detailTitle}>
                                {detailTitle}
                            </span>
                        </>
                    )}
                    <span className="flex-1" />
                    <HogConnectionNotice project={project} />
                    <span id="hogs-header-actions" ref={setHeaderSlot} className="HogsDesk__tools" />
                    <button
                        className="HogsTool"
                        type="button"
                        onClick={() => void copyToClipboard(window.location.href, 'Hog link')}
                        aria-label="Copy link"
                    >
                        <IconCopy />
                    </button>
                    <button
                        ref={settingsButton}
                        className="HogsTool"
                        type="button"
                        aria-label="Hog settings"
                        onClick={() => setSettings(true)}
                    >
                        <IconEllipsis />
                    </button>
                    <button
                        className="HogsTool HogsDesk__show"
                        type="button"
                        aria-label="Show overview"
                        ref={overviewToggle}
                        onClick={toggleOverview}
                    >
                        <IconSidePanel />
                    </button>
                </header>
                <div ref={page} className={section === 'chat' ? 'HogsDesk__chat' : 'HogsDesk__page'} key={section}>
                    <HogSlotsContext.Provider value={slots}>
                        <ErrorBoundary key={section + ':' + (item ?? '')} exceptionProps={{ feature: 'hogs' }}>
                            {snapshot.state.archived ? (
                                <HogArchived project={project} hog={hog} />
                            ) : Panel ? (
                                <Panel {...props} />
                            ) : section === 'facts' ? (
                                <HogFacts {...props} context={context} />
                            ) : section === 'rules' ? (
                                <HogRuleList {...props} context={context} />
                            ) : (
                                <HogKnowledge {...props} context={context} />
                            )}
                        </ErrorBoundary>
                    </HogSlotsContext.Provider>
                </div>
                {!snapshot.state.archived && selectedTask && (
                    <div id="hogs-task-composer" ref={setComposerSlot} className="HogsDesk__composer" />
                )}
                {!snapshot.state.archived &&
                    section !== 'chat' &&
                    (section !== 'needs' || !!item) &&
                    !selectedTask &&
                    !creating && (
                        <div className="HogsDesk__composer">
                            <HogSectionComposer key={section + ':' + (item ?? '')} {...props} section={section} />
                        </div>
                    )}
            </div>
            {overlay && (
                <button
                    className="HogsDesk__backdrop"
                    aria-label="Close overview"
                    onClick={() => {
                        focusToggle.current = true
                        setOverlay(false)
                    }}
                />
            )}
            <ErrorBoundary exceptionProps={{ feature: 'hogs' }}>
                <HogOverview
                    project={project}
                    context={context}
                    section={section}
                    navigate={() => setOverlay(false)}
                    dismiss={() => {
                        focusToggle.current = true
                        setOverview(false)
                        setOverlay(false)
                    }}
                />
            </ErrorBoundary>
            {settings && (
                <HogSettings
                    snapshot={snapshot}
                    project={project}
                    onClose={() => {
                        setSettings(false)
                        requestAnimationFrame(() => settingsButton.current?.focus())
                    }}
                    onLeave={() => router.actions.push(urls.hogs())}
                />
            )}
        </div>
    )
}
