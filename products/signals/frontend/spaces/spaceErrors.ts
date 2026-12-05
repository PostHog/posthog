import { ApiError, readableErrorMessage } from 'lib/api-error'

import type { FileSystemApi } from '~/generated/core/api.schemas'
import { splitPath } from '~/layout/panel-layout/ProjectTree/utils'

import type { SpaceApi, UserBasicApi } from 'products/signals/frontend/generated/api.schemas'

export const RESERVED_SPACE_NAMES: readonly string[] = ['Unfiled', 'Users']
export const SPACE_NAME_MAX_LENGTH = 100
export const SPACE_DESCRIPTION_MAX_LENGTH = 2000

export type SpaceErrorField = 'name' | 'collection_id' | 'description'

export interface ParsedSpaceApiError {
    field: SpaceErrorField | null
    code: string | null
    status: number | null
    message: string
}

function asSpaceErrorField(attr: unknown): SpaceErrorField | null {
    if (attr === 'name' || attr === 'collection_id' || attr === 'description') {
        return attr
    }
    return null
}

export function parseSpaceApiError(error: unknown, fallbackMessage: string): ParsedSpaceApiError {
    const apiError = error instanceof ApiError ? error : null
    const status =
        apiError?.status ??
        (typeof (error as { status?: unknown })?.status === 'number' ? (error as { status: number }).status : null)
    const code =
        apiError?.code ??
        (typeof (error as { code?: unknown })?.code === 'string' ? (error as { code: string }).code : null) ??
        (typeof (error as { data?: { code?: unknown } })?.data?.code === 'string'
            ? (error as { data: { code: string } }).data.code
            : null)
    const rawAttr =
        apiError?.attr ??
        (error as { attr?: unknown; data?: { attr?: unknown } } | null)?.attr ??
        (error as { data?: { attr?: unknown } } | null)?.data?.attr
    const detail =
        apiError?.detail ??
        (typeof (error as { data?: { detail?: unknown } })?.data?.detail === 'string'
            ? (error as { data: { detail: string } }).data.detail
            : null) ??
        readableErrorMessage(error)

    if (status === 409 && code === 'folder_exists') {
        return {
            field: 'name',
            code: 'folder_exists',
            status,
            message: detail || 'A collection with this name already exists. Choose another name.',
        }
    }

    if (status === 501 || code === 'not_implemented') {
        return {
            field: null,
            code: code ?? 'not_implemented',
            status,
            message: detail || 'Automatic space setup is not available yet.',
        }
    }

    const field = asSpaceErrorField(rawAttr)
    if (status === 400) {
        return {
            field,
            code,
            status,
            message: detail || fallbackMessage,
        }
    }

    return {
        field,
        code,
        status,
        message: detail || fallbackMessage,
    }
}

export function validateSpaceNameLocal(rawName: string): string | null {
    const trimmed = rawName.trim()
    if (!trimmed) {
        return 'Give the space a name.'
    }
    if (trimmed.length > SPACE_NAME_MAX_LENGTH) {
        return `Use ${SPACE_NAME_MAX_LENGTH} characters or fewer.`
    }
    if (trimmed.includes('/') || trimmed.includes('\\')) {
        return 'A space name cannot contain a slash.'
    }
    if (RESERVED_SPACE_NAMES.includes(trimmed)) {
        return `"${trimmed}" is a reserved name. Choose another name.`
    }
    return null
}

export function firstLine(text: string): string {
    const line = text
        .split(/\r?\n/)
        .map((part) => part.trim())
        .find((part) => part.length > 0)
    return line ?? ''
}

export function spaceUserDisplayName(user: UserBasicApi | null | undefined): string {
    if (!user) {
        return 'Unknown'
    }
    const fullName = [user.first_name, user.last_name].filter(Boolean).join(' ').trim()
    return fullName || user.email || 'Unknown'
}

export function collectionDisplayName(path: string): string {
    const parts = splitPath(path)
    return parts[parts.length - 1] ?? path
}

export function filterAdoptableCollections(
    entries: readonly FileSystemApi[],
    existingSpaces: readonly SpaceApi[]
): FileSystemApi[] {
    const takenIds = new Set(existingSpaces.map((space) => space.collection_id))
    return entries
        .filter((entry) => {
            if (entry.type !== 'folder' || entry.shortcut) {
                return false
            }
            const segments = splitPath(entry.path)
            if (entry.depth !== null && entry.depth !== 1) {
                return false
            }
            if (segments.length !== 1) {
                return false
            }
            if (RESERVED_SPACE_NAMES.includes(segments[0])) {
                return false
            }
            return !takenIds.has(entry.id)
        })
        .sort((a, b) => collectionDisplayName(a.path).localeCompare(collectionDisplayName(b.path)))
}
