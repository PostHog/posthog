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
import { HogConversation } from './HogConversation'
import { HogForm } from './HogForm'
import { HogList } from './HogList'
import { meepLogic } from './meepLogic'

export const scene: SceneExport = {
    component: MeepScene,
    paramsToProps: ({ params }) => ({ id: params.id }),
}

function MeepWorkspace({ project, id }: { project: number; id?: string }): JSX.Element {
    const { isDarkModeOn } = useValues(themeLogic)
    const { refresh } = useActions(meepLogic({ project }))
    return (
        <SceneContent>
            <div className="mx-auto flex w-full max-w-3xl flex-col gap-6 py-4">
                {id ? (
                    <>
                        <Link to={urls.meep()} className="self-start">
                            All Hogs
                        </Link>
                        <HogConversation key={id} project={project} hog={id} />
                    </>
                ) : (
                    <>
                        <header className="flex items-center justify-between gap-4 border-b pb-3">
                            <h1 className="m-0">
                                <img src={isDarkModeOn ? darkWordmark : wordmark} width={148} alt="Meep" />
                            </h1>
                            <img src={floatingHog} className="MeepFloat" width={100} alt="" />
                        </header>
                        <section>
                            <h2>Your Hogs</h2>
                            <HogList project={project} />
                        </section>
                        <section>
                            <h2>New Hog</h2>
                            <HogForm
                                project={project}
                                onSaved={(newId) => {
                                    refresh()
                                    router.actions.push(urls.meepHog(newId))
                                }}
                            />
                        </section>
                    </>
                )}
            </div>
        </SceneContent>
    )
}

function MeepScene({ id }: { id?: string }): JSX.Element {
    const { currentTeamId } = useValues(teamLogic)
    return currentTeamId ? (
        <MeepWorkspace key={currentTeamId} project={currentTeamId} id={id} />
    ) : (
        <p role="status">Loading project…</p>
    )
}
