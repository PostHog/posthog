import './meepWorkspace.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconArchive, IconBell, IconFolder, IconPlus } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'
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
import { HogWorkspace } from './HogWorkspace'
import { meepLogic } from './meepLogic'

export const scene: SceneExport = {
    component: MeepScene,
    paramsToProps: ({ params }) => ({ id: params.id }),
}

function MeepHome({ project, area }: { project: number; area?: string }): JSX.Element {
    const { hogs } = useValues(meepLogic({ project }))
    const { refresh } = useActions(meepLogic({ project }))
    if (area === 'new' || (!area && hogs && Object.keys(hogs).length === 0)) {
        const Form = area === 'new' ? HogForm : FirstHog
        return (
            <div className="MeepLanding">
                <div className="MeepNew">
                    <Form
                        project={project}
                        onSaved={(id) => {
                            refresh()
                            router.actions.push(hogUrl(id))
                        }}
                    />
                </div>
            </div>
        )
    }
    const waiting = Object.values(hogs ?? {})
        .map((snapshot) => {
            const context = hogContext(snapshot)
            return { context, items: sectionItems(context, 'needs') }
        })
        .filter(({ items }) => items.length > 0)
    return (
        <div className="MeepLanding">
            <header className="MeepHomeBar">
                <h1>
                    {area === 'hogs' ? <IconFolder /> : area === 'archived' ? <IconArchive /> : <IconBell />}
                    {area === 'hogs' ? 'Your Hogs' : area === 'archived' ? 'Archived Hogs' : 'Needs you'}
                </h1>
                <Button size="sm" variant="outline" render={<LinkPrimitive to={urls.meep() + '?area=new'} />}>
                    <IconPlus />
                    New Hog
                </Button>
            </header>
            {area === 'hogs' || area === 'archived' ? (
                <div className="MeepSection">
                    <HogList project={project} archived={area === 'archived'} />
                </div>
            ) : (
                <div className="MeepAttention">
                    {!hogs ? (
                        <HogLoading label="Loading Hogs…" />
                    ) : waiting.length ? (
                        waiting.map(({ context, items }) => (
                            <section className="MeepAttention__group" key={context.topic.id}>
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
                                        <article className="MeepAttention__item" key={entry.id}>
                                            <div>
                                                <Link to={target}>
                                                    <strong>{entry.label}</strong>
                                                </Link>
                                                <p>
                                                    {stripMarkdown(
                                                        task?.input_question ??
                                                            reason ??
                                                            task?.result ??
                                                            task?.instructions ??
                                                            thread?.summary ??
                                                            ''
                                                    )}
                                                </p>
                                            </div>
                                            <Link to={target} className="MeepAttention__review">
                                                {task?.input_question || thread ? 'Reply' : 'Review'}
                                            </Link>
                                        </article>
                                    )
                                })}
                            </section>
                        ))
                    ) : (
                        <div className="MeepQuiet">
                            <HogFloat size={188} />
                            <h2>Nothing needs you</h2>
                            <p>Your Hogs are working on their own.</p>
                        </div>
                    )}
                </div>
            )}
        </div>
    )
}

function MeepScene({ id }: { id?: string }): JSX.Element {
    const { location } = useValues(router)
    const params = new URLSearchParams(location.search)
    const section = params.get('section')
    const area = params.get('area') ?? undefined
    const item = params.get('item') ?? undefined
    const { currentTeamId } = useValues(teamLogic)
    const page: HogSection = section && Object.hasOwn(sections, section) ? (section as keyof typeof sections) : 'chat'
    return (
        <SceneContent className="MeepScene" data-quill>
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
                    <MeepHome key={currentTeamId} project={currentTeamId} area={area} />
                )
            ) : (
                <HogLoading label="Loading project…" />
            )}
        </SceneContent>
    )
}
