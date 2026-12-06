import { isUUIDLike } from 'lib/utils/guards'

import type { SpaceApi } from 'products/signals/frontend/generated/api.schemas'

export type SpaceId = SpaceApi['id']

export function isSpaceId(value: string | undefined): value is SpaceId {
    return typeof value === 'string' && isUUIDLike(value)
}

export const SPACE_SECTIONS = ['overview', 'reports', 'scouts', 'specs', 'context'] as const
export type SpaceSection = (typeof SPACE_SECTIONS)[number]

export const SPACE_SECTION_LABEL: Record<SpaceSection, string> = {
    overview: 'Overview',
    reports: 'Reports',
    scouts: 'Scouts',
    specs: 'Specs',
    context: 'Context',
}

export function isSpaceSection(value: string | undefined): value is SpaceSection {
    return value !== undefined && (SPACE_SECTIONS as readonly string[]).includes(value)
}

export function spaceSectionFromPath(pathname: string): SpaceSection {
    const segments = pathname.split('/').filter(Boolean)
    const spacesIndex = segments.lastIndexOf('spaces')
    const section = spacesIndex >= 0 ? segments[spacesIndex + 2] : undefined
    return isSpaceSection(section) ? section : 'overview'
}
