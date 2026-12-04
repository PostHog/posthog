// PROTOTYPE (throwaway, branch prototype/messaging-overview only).
// Round 3: two takes on the revamped hub on /messaging, switchable with `?variant=A1|A2`
// (`A` still opens A1), each with `?state=data|empty`. All data is invented.
import { SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'

import { Hub } from './Hub/Hub'
import { PrototypeSwitcher, usePrototypeParams } from './PrototypeSwitcher'

export const scene: SceneExport = {
    component: MessagingOverviewScene,
}

export function MessagingOverviewScene(): JSX.Element {
    const { variant, state } = usePrototypeParams()
    const empty = state === 'empty'
    return (
        <SceneContent className="pb-24">
            <SceneTitleSection
                name="Messaging"
                description="Every email and push you send, and whether it got people to activate."
                resourceType={{ type: 'broadcasts' }}
            />
            <Hub key={`${variant}-${state}`} look={variant === 'A2' ? 'signals' : 'editorial'} empty={empty} />
            <PrototypeSwitcher />
        </SceneContent>
    )
}
