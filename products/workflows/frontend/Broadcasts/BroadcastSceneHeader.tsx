import { useActions, useValues } from 'kea'

import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'

import { broadcastWizardLogic } from './broadcastWizardLogic'

export interface BroadcastSceneHeaderProps {
    canEdit?: boolean
    nameSuffix?: React.ReactNode
    actions?: JSX.Element
}

export function BroadcastSceneHeader({ canEdit = false, nameSuffix, actions }: BroadcastSceneHeaderProps): JSX.Element {
    const { name, broadcast, broadcastLoading } = useValues(broadcastWizardLogic)
    const { setName, saveName } = useActions(broadcastWizardLogic)

    return (
        <div onBlur={(e) => (e.target as HTMLElement).getAttribute('name') === 'name' && saveName()}>
            <SceneTitleSection
                name={name}
                description={null}
                resourceType={{ type: 'broadcasts' }}
                canEdit={canEdit}
                onNameChange={setName}
                renameDebounceMs={0}
                isLoading={broadcastLoading && !broadcast}
                nameSuffix={nameSuffix}
                actions={actions}
            />
        </div>
    )
}
