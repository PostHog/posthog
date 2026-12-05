import './hogsWorkspace.scss'
import './hogWork.scss'

import { useActions, useMountedLogic, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect } from 'react'

import {
    IconArchive,
    IconBell,
    IconChevronRight,
    IconFlag,
    IconFolder,
    IconMessage,
    IconPlus,
    IconStopFilled,
    IconWarning,
} from '@posthog/icons'
import { Button } from '@posthog/quill'

import { NotFound } from 'lib/components/NotFound'
import { FEATURE_FLAGS } from 'lib/constants'
import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { stripMarkdown } from 'lib/utils/markdown'
import { SceneExport } from 'scenes/sceneTypes'
import { personalCodexIntegrationLogic } from 'scenes/settings/user/personalCodexIntegrationLogic'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { todayShellLogic } from '~/layout/today/todayShellLogic'
import { TodaySidebarBreadcrumb } from '~/layout/today/TodaySidebarBreadcrumb'

import { HogConnectionNotice } from './HogConnectionNotice'
import { HogDeskSkeleton } from './HogDeskSkeleton'
import { HogFloat } from './HogFloat'
import { FirstHog, HogForm } from './HogForm'
import { HogList } from './HogList'
import { HogListSkeleton } from './HogListSkeleton'
import { HogLoadError } from './HogLoadError'
import { HogPortrait } from './HogPortrait'
import { HogSection, hogContext, hogUrl, sectionItems, sections } from './hogSections'
import { hogsLogic } from './hogsLogic'
import { HogWorkspace } from './HogWorkspace'
import { heldOutcome } from './hogWorkState'

export const scene: SceneExport = {
    component: HogsScene,
    paramsToProps: ({ params }) => ({ id: params.id }),
}

function HogsHome({ project, area }: { project: number; area?: string }): JSX.Element {
    const { hogs, error } = useValues(hogsLogic({ project }))
    const { refresh } = useActions(hogsLogic({ project }))
    const { sidebarBreadcrumbShown } = useValues(todayShellLogic)
    const waiting = Object.values(hogs ?? {})
        .map((snapshot) => {
            const context = hogContext(snapshot)
            return { context, items: sectionItems(context, 'needs') }
        })
        .filter(({ items }) => items.length > 0)
    const first = !area && hogs && Object.keys(hogs).length === 0
    const creating = area === 'new' || first
    const Form = area === 'new' ? HogForm : FirstHog
    return (
        <div className="HogsLanding">
            <header className="HogsHomeBar">
                {sidebarBreadcrumbShown && <TodaySidebarBreadcrumb />}
                <h1>
                    {area === 'new' ? (
                        <IconPlus />
                    ) : area === 'hogs' || first ? (
                        <IconFolder />
                    ) : area === 'archived' ? (
                        <IconArchive />
                    ) : (
                        <IconBell />
                    )}
                    {area === 'new'
                        ? 'New Hog'
                        : area === 'hogs' || first
                          ? 'Your Hogs'
                          : area === 'archived'
                            ? 'Archived Hogs'
                            : 'Needs you'}
                </h1>
                <span className="flex-1" />
                <HogConnectionNotice project={project} />
                {!creating && (
                    <Button
                        size="sm"
                        variant="outline"
                        nativeButton={false}
                        render={<LinkPrimitive to={urls.hogs() + '?area=new'} />}
                    >
                        <IconPlus />
                        New Hog
                    </Button>
                )}
            </header>
            <div className="HogsLanding__body">
                {creating ? (
                    <div className="HogsNew">
                        <Form
                            project={project}
                            onSaved={(id) => {
                                refresh()
                                router.actions.push(hogUrl(id))
                            }}
                        />
                    </div>
                ) : area === 'hogs' || area === 'archived' ? (
                    <div className="HogsSection">
                        <HogList project={project} archived={area === 'archived'} />
                    </div>
                ) : (
                    <div className="HogsAttention">
                        {!hogs && error ? (
                            <HogLoadError project={project} />
                        ) : !hogs ? (
                            <HogListSkeleton label="Loading Hogs" />
                        ) : waiting.length ? (
                            waiting.map(({ context, items }) => (
                                <section className="HogsAttention__group" key={context.topic.id}>
                                    <h2>
                                        <HogPortrait topic={context.topic} size={22} />
                                        <Link to={hogUrl(context.topic.id)}>{context.topic.name}</Link>
                                        <small>{items.length}</small>
                                    </h2>
                                    {items.map((entry) => {
                                        const task = context.tasks?.find((t) => t.id === entry.id)
                                        const thread = context.threads.find((t) => t.id === entry.id)
                                        const reason =
                                            typeof thread?.state === 'object' && thread.state?.NeedsYou
                                                ? thread.state.NeedsYou.reason
                                                : undefined
                                        const target = hogUrl(context.topic.id, 'needs', entry.id)
                                        const outcome =
                                            task && task.assignment !== 'Human' && !task.review_before_start
                                                ? heldOutcome(context, task)
                                                : 'waiting'
                                        return (
                                            <Link
                                                to={target}
                                                className="HogsNeedsRow"
                                                data-tone={outcome === 'failed' ? 'danger' : undefined}
                                                key={entry.id}
                                            >
                                                <span className="HogsNeedsRow__icon">
                                                    {task?.input_question ? (
                                                        <IconMessage />
                                                    ) : outcome === 'failed' ? (
                                                        <IconWarning />
                                                    ) : outcome === 'stopped' ? (
                                                        <IconStopFilled />
                                                    ) : (
                                                        <IconFlag />
                                                    )}
                                                </span>
                                                <span className="HogsNeedsRow__text">
                                                    <strong>{entry.label}</strong>
                                                    <small>
                                                        {stripMarkdown(
                                                            task?.input_question ??
                                                                reason ??
                                                                task?.result ??
                                                                task?.instructions ??
                                                                thread?.summary ??
                                                                ''
                                                        )}
                                                    </small>
                                                </span>
                                                <span className="HogsNeedsRow__meta">
                                                    <IconChevronRight />
                                                </span>
                                            </Link>
                                        )
                                    })}
                                </section>
                            ))
                        ) : (
                            <div className="HogsQuiet">
                                <HogFloat size={188} />
                                <h2>Nothing needs you</h2>
                                <p>Your Hogs are working on their own.</p>
                            </div>
                        )}
                    </div>
                )}
            </div>
        </div>
    )
}

function HogsScene({ id }: { id?: string }): JSX.Element {
    const { location } = useValues(router)
    const params = new URLSearchParams(location.search)
    const section = params.get('section')
    const area = params.get('area') ?? undefined
    const item = params.get('item') ?? undefined
    const { currentTeamId } = useValues(teamLogic)
    const known = !section || Object.hasOwn(sections, section)
    const page: HogSection = known && section ? (section as keyof typeof sections) : 'chat'
    const { featureFlags } = useValues(featureFlagLogic)
    useMountedLogic(personalCodexIntegrationLogic)
    useEffect(() => {
        if (id && !known) {
            router.actions.replace(hogUrl(id))
        }
    }, [id, known])
    const available = Boolean(featureFlags[FEATURE_FLAGS.HOGS] && featureFlags[FEATURE_FLAGS.TODAY_RAIL_NAV])
    if (!available) {
        return <NotFound object="page" />
    }
    return (
        <SceneContent className="HogsScene" data-quill>
            {currentTeamId ? (
                id ? (
                    <HogWorkspace
                        key={currentTeamId + ':' + id}
                        project={currentTeamId}
                        hog={id}
                        section={page}
                        item={item}
                    />
                ) : (
                    <HogsHome key={currentTeamId} project={currentTeamId} area={area} />
                )
            ) : id ? (
                <HogDeskSkeleton section={page} item={item} />
            ) : (
                <HogListSkeleton label="Loading project" />
            )}
        </SceneContent>
    )
}
