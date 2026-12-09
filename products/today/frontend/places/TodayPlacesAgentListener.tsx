import { useActions } from 'kea'

import { todayPlacesLogic } from '~/layout/today/places/todayPlacesLogic'

import { useToolStreamListener } from 'products/posthog_ai/frontend/api/logics'

const PLACES_WRITE_TOOLS = [
    'places-create',
    'places-update',
    'places-delete',
    'places-items-add',
    'places-items-update',
    'places-items-remove',
    'places-items-move',
    'places-icon-update',
    'places-display-update',
    'places-reset',
]

export function TodayPlacesAgentListener(): null {
    const { loadPlaces } = useActions(todayPlacesLogic)
    useToolStreamListener({
        tools: PLACES_WRITE_TOOLS,
        onEvent: (event) => {
            if (event.phase === 'completed') {
                loadPlaces()
            }
        },
    })
    return null
}
