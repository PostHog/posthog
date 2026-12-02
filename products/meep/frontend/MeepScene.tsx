import './meepWorkspace.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { Link } from 'lib/lemon-ui/Link'
import { themeLogic } from 'lib/logic/themeLogic'
import { SceneExport } from 'scenes/sceneTypes'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { SceneContent } from '~/layout/scenes/components/SceneContent'

import darkWordmark from '../desktop/apps/meep/assets/brand/wordmark-dark.png'
import wordmark from '../desktop/apps/meep/assets/brand/wordmark.png'
import floatingHog from '../desktop/apps/meep/assets/needs/float-1.png'
import { HogForm } from './HogForm'
import { HogList } from './HogList'
import { HogPortrait } from './HogPortrait'
import { HogSection, hogContext, hogUrl, sectionItems, sections } from './hogSections'
import { HogWorkspace } from './HogWorkspace'
import { meepLogic } from './meepLogic'

export const scene: SceneExport = {
    component: MeepScene,
    paramsToProps: ({ params }) => ({ id: params.id }),
}

function MeepHome({ project, area }: { project: number; area?: string }): JSX.Element {
    const { isDarkModeOn } = useValues(themeLogic)
    const { hogs } = useValues(meepLogic({ project }))
    const { refresh } = useActions(meepLogic({ project }))
    if (area === 'new') {
        return (
            <div className="MeepLanding">
                <div className="MeepNew">
                    <HogForm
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
                <img src={isDarkModeOn ? darkWordmark : wordmark} width={86} alt="Meep" />
                <Link to={urls.meep() + '?area=new'}>New Hog</Link>
            </header>
            {area === 'hogs' ? (
                <div className="MeepSection">
                    <h1>Your Hogs</h1>
                    <HogList project={project} />
                </div>
            ) : (
                <div className="MeepAttention">
                    <h1>Needs you</h1>
                    {!hogs ? (
                        <p role="status">Loading Hogs…</p>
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
                                                    {task?.input_question ??
                                                        reason ??
                                                        task?.result ??
                                                        task?.instructions ??
                                                        thread?.summary}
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
                            <img src={floatingHog} className="MeepFloat" width={144} alt="" />
                            <h2>All caught up</h2>
                            <p>Your Hogs will let you know when they need you.</p>
                            <Link to={urls.meep() + '?area=hogs'}>Your Hogs</Link>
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
                <p role="status">Loading project…</p>
            )}
        </SceneContent>
    )
}
