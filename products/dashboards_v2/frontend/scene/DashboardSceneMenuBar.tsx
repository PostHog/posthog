import { useValues } from 'kea'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { SceneMenuBar, SceneMenuBarMenu } from '~/layout/scenes/components/SceneMenuBar'

// TODO(2026-12-01): move the dashboard's ⋯ actions into File and Edit; until then the menus show disabled.
export function DashboardSceneMenuBar(): JSX.Element | null {
    const { featureFlags } = useValues(featureFlagLogic)
    if (!featureFlags[FEATURE_FLAGS.SCENE_MENU_BAR]) {
        return null
    }
    return (
        <SceneMenuBar>
            <SceneMenuBarMenu label="File" disabled>
                {null}
            </SceneMenuBarMenu>
            <SceneMenuBarMenu label="Edit" disabled>
                {null}
            </SceneMenuBarMenu>
        </SceneMenuBar>
    )
}
