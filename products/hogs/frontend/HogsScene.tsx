import './hogsWorkspace.scss'
import './hogWork.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import {
    IconArchive,
    IconBell,
    IconChevronRight,
    IconFlag,
    IconFolder,
    IconMessage,
    IconPlus,
    IconWarning,
} from '@posthog/icons'
import { Button } from '@posthog/quill'

import { NotFound } from 'lib/components/NotFound'
import { FEATURE_FLAGS } from 'lib/constants'
import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { stripMarkdown } from 'lib/utils/markdown'
import { SceneExport } from 'scenes/sceneTypes'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { SceneContent } from '~/layout/scenes/components/SceneContent'

import { HogFloat } from './HogFloat'
import { FirstHog, HogForm } from './HogForm'
import { HogList } from './HogList'
import { HogLoading } from './HogLoading'
import { HogPortrait } from './HogPortrait'
import { HogSection, hogContext, hogUrl, sectionItems, sections } from './hogSections'
import { hogsLogic } from './hogsLogic'
import { HogWorkspace } from './HogWorkspace'

export const scene: SceneExport = {
    component: HogsScene,
    paramsToProps: ({ params }) => ({ id: params.id }),
}

function HogsHome({ project, area }: { project: number; area?: string }): JSX.Element {
    const { hogs, error } = useValues(hogsLogic({ project }))
    const { refresh } = useActions(hogsLogic({ project }))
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
                {!creating && (
                    <Button size="sm" variant="outline" render={<LinkPrimitive to={urls.hogs() + '?area=new'} />}>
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
                            <div role="alert">
                                Could not load Hogs. <Button onClick={refresh}>Retry</Button>
                            </div>
                        ) : !hogs ? (
                            <HogLoading label="Loading Hogs…" />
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
                                        return (
                                            <Link
                                                to={target}
                                                className="HogsNeedsRow"
                                                data-tone={
                                                    task && !task.input_question && task.result && !task.action
                                                        ? 'danger'
                                                        : undefined
                                                }
                                                key={entry.id}
                                            >
                                                <span className="HogsNeedsRow__icon">
                                                    {task?.input_question ? (
                                                        <IconMessage />
                                                    ) : task && task.result && !task.action ? (
                                                        <IconWarning />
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
    const page: HogSection = section && Object.hasOwn(sections, section) ? (section as keyof typeof sections) : 'chat'
    const { featureFlags } = useValues(featureFlagLogic)
    if (!featureFlags[FEATURE_FLAGS.HOGS]) {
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
            ) : (
                <HogLoading label="Loading project…" />
            )}
        </SceneContent>
    )
}
