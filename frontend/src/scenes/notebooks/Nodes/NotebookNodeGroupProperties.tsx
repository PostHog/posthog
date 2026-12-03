import { useActions, useValues } from 'kea'

import { NotFound } from 'lib/components/NotFound'
import { userPreferencesLogic } from 'lib/logic/userPreferencesLogic'
import { createPostHogWidgetNode } from 'scenes/notebooks/Nodes/NodeWrapper'

import { PropertyDefinitionType } from '~/types'

import { groupLogic } from 'products/groups/frontend/logics/groupLogic'

import { NotebookNodeType } from '../types'
import { NotebookNodeSkeleton } from './components/NotebookNodeSkeleton'
import { Properties } from './components/Properties'
import { notebookNodeLogic } from './notebookNodeLogic'

const Component = (): JSX.Element | null => {
    const { expanded } = useValues(notebookNodeLogic)

    const { groupData, groupDataLoading } = useValues(groupLogic)
    const { pinnedGroupProperties } = useValues(userPreferencesLogic)
    const { pinGroupProperty, unpinGroupProperty } = useActions(userPreferencesLogic)

    if (groupDataLoading) {
        return <NotebookNodeSkeleton className="h-6" />
    } else if (!groupData) {
        return <NotFound object="group" />
    }

    if (!expanded) {
        return null
    }

    return (
        <Properties
            key={`${groupData.group_type_index}-${groupData.group_key}`}
            properties={groupData.group_properties || {}}
            pinnedProperties={pinnedGroupProperties}
            onPin={pinGroupProperty}
            onUnpin={unpinGroupProperty}
            type={PropertyDefinitionType.Group}
        />
    )
}

export const NotebookNodeGroupProperties = createPostHogWidgetNode({
    nodeType: NotebookNodeType.GroupProperties,
    titlePlaceholder: 'Properties',
    Component,
    resizeable: false,
    expandable: true,
    startExpanded: true,
    attributes: {},
})
