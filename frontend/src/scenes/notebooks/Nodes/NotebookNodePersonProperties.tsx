import { useActions, useValues } from 'kea'

import { NotFound } from 'lib/components/NotFound'
import { userPreferencesLogic } from 'lib/logic/userPreferencesLogic'
import { createPostHogWidgetNode } from 'scenes/notebooks/Nodes/NodeWrapper'

import { PropertyDefinitionType } from '~/types'

import { personLogic } from 'products/persons/frontend/logics/personLogic'

import { NotebookNodeProps, NotebookNodeType } from '../types'
import { NotebookNodeSkeleton } from './components/NotebookNodeSkeleton'
import { Properties } from './components/Properties'
import { notebookNodeLogic } from './notebookNodeLogic'

const Component = ({ attributes }: NotebookNodeProps<NotebookNodePersonPropertiesAttributes>): JSX.Element | null => {
    const { id, distinctId } = attributes

    const { expanded } = useValues(notebookNodeLogic)

    const logic = personLogic({ id, distinctId })
    const { person, personLoading } = useValues(logic)
    const { pinnedPersonProperties } = useValues(userPreferencesLogic)
    const { pinPersonProperty, unpinPersonProperty } = useActions(userPreferencesLogic)

    if (personLoading) {
        return <NotebookNodeSkeleton className="h-6" />
    } else if (!person) {
        return <NotFound object="person" />
    }

    if (!expanded) {
        return null
    }

    return (
        <Properties
            key={id}
            properties={person.properties || {}}
            pinnedProperties={pinnedPersonProperties}
            onPin={pinPersonProperty}
            onUnpin={unpinPersonProperty}
            type={PropertyDefinitionType.Person}
        />
    )
}

type NotebookNodePersonPropertiesAttributes = {
    id: string
    distinctId: string
}

export const NotebookNodePersonProperties = createPostHogWidgetNode({
    nodeType: NotebookNodeType.PersonProperties,
    titlePlaceholder: 'Properties',
    Component,
    resizeable: false,
    expandable: true,
    startExpanded: true,
    attributes: {
        id: {},
        distinctId: {},
    },
})
