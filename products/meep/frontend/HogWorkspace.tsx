import './hogWork.scss'
import './meepWorkspace.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'

import { IconChevronRight, IconCopy, IconEllipsis, IconSidePanel } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { useEventListener } from 'lib/hooks/useEventListener'
import { useLocalStorage } from 'lib/hooks/useLocalStorage'
import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { urls } from 'scenes/urls'

import { HogArchived } from './HogArchived'
import { HogConversation } from './HogConversation'
import { HogDeskSkeleton } from './HogDeskSkeleton'
import { HogFiles } from './HogFiles'
import { HogFloat } from './HogFloat'
import { HogKnowledge } from './HogKnowledge'
import { HogOverview } from './HogOverview'
import { HogPortrait } from './HogPortrait'
import { HogSectionComposer } from './HogSectionComposer'
import { HogSection, hogContext, hogUrl, sectionItems, sections } from './hogSections'
import { HogSettings } from './HogSettings'
import { HogSources } from './HogSources'
import { HogBoard, HogInbox, HogNeeds, HogRoutines } from './HogWork'
import { meepLogic } from './meepLogic'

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
    const { hogs, archivedHogs, error } = useValues(meepLogic({ project }))
    const { refresh } = useActions(meepLogic({ project }))
    const [overview, setOverview] = useLocalStorage('meep.overview', true)
    const [overlay, setOverlay] = useState(false)
    const [settings, setSettings] = useState(false)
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
                ?.querySelector<HTMLElement>('.MeepOverview [aria-current="page"], .MeepOverview nav a')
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
        return error ? (
            <section className="MeepWorkZero">
                <h3>Could not load this Hog</h3>
                <p>{error}</p>
                <Button variant="outline" onClick={refresh}>
                    Try again
                </Button>
            </section>
        ) : (
            <HogDeskSkeleton />
        )
    }
    const snapshot = hogs[hog] ?? archivedHogs[hog]
    if (!snapshot) {
        return (
            <section className="MeepWorkZero">
                <HogFloat size={112} />
                <h3>This Hog is not available</h3>
                <p>It may have been deleted, or it belongs to another project.</p>
                <Button variant="outline" nativeButton={false} render={<LinkPrimitive to={urls.meep()} />}>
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
        item && section !== 'chat'
            ? section === 'files'
                ? item.split('/').at(-1)
                : creating
                  ? section === 'tasks'
                      ? 'New task'
                      : 'New routine'
                  : (selectedTask?.title ?? sectionItems(context, section).find((row) => row.id === item)?.label)
            : null
    return (
        <div ref={desk} className="MeepDesk" data-overview={overview} data-overlay={overlay}>
            <div className="MeepDesk__primary">
                <header className="MeepDesk__bar">
                    <Link to={hogUrl(hog)} className="MeepDesk__crumb">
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
                                className="MeepDesk__parent"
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
                            <span className="MeepDesk__detail" title={detailTitle}>
                                {detailTitle}
                            </span>
                        </>
                    )}
                    <span className="flex-1" />
                    <span id="meep-header-actions" className="MeepDesk__tools" />
                    <button
                        className="MeepTool"
                        type="button"
                        onClick={() => void copyToClipboard(window.location.href, 'Hog link')}
                        aria-label="Copy link"
                        title="Copy link"
                    >
                        <IconCopy />
                    </button>
                    <button
                        ref={settingsButton}
                        className="MeepTool"
                        type="button"
                        aria-label="Hog settings"
                        title="Hog settings"
                        onClick={() => setSettings(true)}
                    >
                        <IconEllipsis />
                    </button>
                    <button
                        className="MeepTool MeepDesk__show"
                        type="button"
                        aria-label="Show overview"
                        title="Show overview"
                        ref={overviewToggle}
                        onClick={toggleOverview}
                    >
                        <IconSidePanel />
                    </button>
                </header>
                <div ref={page} className={section === 'chat' ? 'MeepDesk__chat' : 'MeepDesk__page'} key={section}>
                    {snapshot.state.archived ? (
                        <HogArchived project={project} hog={hog} onSettings={() => setSettings(true)} />
                    ) : Panel ? (
                        <Panel {...props} />
                    ) : (
                        <HogKnowledge {...props} section={section as 'mission' | 'facts' | 'rules'} context={context} />
                    )}
                </div>
                {!snapshot.state.archived && selectedTask && (
                    <div id="meep-task-composer" className="MeepDesk__composer" />
                )}
                {!snapshot.state.archived &&
                    section !== 'chat' &&
                    (section !== 'needs' || !!item) &&
                    !selectedTask &&
                    !creating && (
                        <div className="MeepDesk__composer">
                            <HogSectionComposer key={section + ':' + (item ?? '')} {...props} section={section} />
                        </div>
                    )}
            </div>
            {overlay && (
                <button
                    className="MeepDesk__backdrop"
                    aria-label="Close overview"
                    onClick={() => {
                        focusToggle.current = true
                        setOverlay(false)
                    }}
                />
            )}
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
            {settings && (
                <HogSettings
                    snapshot={snapshot}
                    project={project}
                    onClose={() => {
                        setSettings(false)
                        requestAnimationFrame(() => settingsButton.current?.focus())
                    }}
                    onLeave={() => router.actions.push(urls.meep())}
                />
            )}
        </div>
    )
}
