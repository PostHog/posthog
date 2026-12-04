import { useActions } from 'kea'

import { ContextMenuCheckboxItem, ContextMenuGroup, ContextMenuLabel } from '@posthog/quill'

import { TodayPlace } from './todayPlaces'
import { todayPlacesLogic } from './todayPlacesLogic'

export function TodayPlaceAutoSectionsMenuGroup({ place }: { place: TodayPlace }): JSX.Element {
    const { updatePlace } = useActions(todayPlacesLogic)
    return (
        <ContextMenuGroup>
            <ContextMenuLabel>Automatic sections</ContextMenuLabel>
            <ContextMenuCheckboxItem
                checked={place.showPinned}
                onCheckedChange={() => updatePlace(place.id, { showPinned: !place.showPinned })}
            >
                Pinned
            </ContextMenuCheckboxItem>
            <ContextMenuCheckboxItem
                checked={place.showRecents}
                onCheckedChange={() => updatePlace(place.id, { showRecents: !place.showRecents })}
            >
                Recents
            </ContextMenuCheckboxItem>
            <ContextMenuCheckboxItem
                checked={!!place.allProducts}
                onCheckedChange={() => updatePlace(place.id, { allProducts: !place.allProducts })}
            >
                From all products
            </ContextMenuCheckboxItem>
        </ContextMenuGroup>
    )
}
