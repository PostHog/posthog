import { useValues } from 'kea'

import { inboxFiltersLogic } from '../../inbox/logics/inboxFiltersLogic'
import { SpaceFilterSubMenuContent } from './SpaceFilterSubMenuContent'

export function SpaceFilterSubMenu(): JSX.Element | null {
    const { spaceFilterAvailable } = useValues(inboxFiltersLogic)
    if (!spaceFilterAvailable) {
        return null
    }
    return <SpaceFilterSubMenuContent />
}
