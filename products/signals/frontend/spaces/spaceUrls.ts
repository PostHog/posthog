import { combineUrl } from 'kea-router'

import { urls } from 'scenes/urls'

import type { SpaceId, SpaceSection } from './spaceTypes'

export const INBOX_SPACES_PATH = '/inbox/spaces'
export const INBOX_SPACE_ROUTE = '/inbox/spaces/:spaceId'
export const INBOX_SPACE_SECTION_ROUTE = '/inbox/spaces/:spaceId/:section'

export function inboxSpacesUrl(): string {
    return INBOX_SPACES_PATH
}

export function inboxSpaceUrl(
    spaceId: SpaceId,
    section: SpaceSection = 'overview',
    searchParams?: Record<string, any>
): string {
    const base =
        section === 'overview'
            ? `${INBOX_SPACES_PATH}/${encodeURIComponent(spaceId)}`
            : `${INBOX_SPACES_PATH}/${encodeURIComponent(spaceId)}/${section}`
    return searchParams && Object.keys(searchParams).length > 0 ? combineUrl(base, searchParams).url : base
}

export function inboxSpaceSpecUrl(spaceId: SpaceId, specId: string): string {
    return inboxSpaceUrl(spaceId, 'specs', { spec: specId })
}

export function spaceCollectionLibraryUrl(collectionPath: string): string {
    return urls.analyticsList({ folder: collectionPath })
}

export function spaceNotebookUrl(notebookShortId: string): string {
    return urls.notebook(notebookShortId)
}
