// PROTOTYPE (throwaway, branch prototype/messaging-overview only).
// Round 2: three layouts of a message-level Messaging overview on /messaging, switchable with
// `?variant=A|B|C`, each with `?state=data|empty`. All data is invented.
import { SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'

import { PrototypeSwitcher, usePrototypeParams } from './PrototypeSwitcher'
import { VariantA } from './VariantA/VariantA'
import { VariantB } from './VariantB/VariantB'
import { VariantC } from './VariantC/VariantC'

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
            {variant === 'A' && <VariantA key={state} empty={empty} />}
            {variant === 'B' && <VariantB key={state} empty={empty} />}
            {variant === 'C' && <VariantC key={state} empty={empty} />}
            <PrototypeSwitcher />
        </SceneContent>
    )
}
