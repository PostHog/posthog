import './hogsWorkspace.scss'
import './hogWork.scss'

import { useMountedLogic, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect } from 'react'

import { NotFound } from 'lib/components/NotFound'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { SceneExport } from 'scenes/sceneTypes'
import { personalCodexIntegrationLogic } from 'scenes/settings/user/personalCodexIntegrationLogic'
import { teamLogic } from 'scenes/teamLogic'

import { SceneContent } from '~/layout/scenes/components/SceneContent'

import { HogDeskSkeleton } from './HogDeskSkeleton'
import { HogListSkeleton } from './HogListSkeleton'
import { HogSection, hogUrl, sections } from './hogSections'
import { HogsHome } from './HogsHome'
import { HogWorkspace } from './HogWorkspace'

export const scene: SceneExport = {
    component: HogsScene,
    paramsToProps: ({ params }) => ({ id: params.id }),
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
