import { ApiError, readableErrorMessage } from 'lib/api-error'

import type { FileSystemApi } from '~/generated/core/api.schemas'
import { splitPath } from '~/layout/panel-layout/ProjectTree/utils'

import type { SpaceApi, UserBasicApi } from 'products/signals/frontend/generated/api.schemas'

export const RESERVED_SPACE_NAMES: readonly string[] = ['Unfiled', 'Users']
export const SPACE_NAME_MAX_LENGTH = 100
export const SPACE_DESCRIPTION_MAX_LENGTH = 2000

export type SpaceErrorField = 'name' | 'collection_id' | 'description'

export const SPACE_ERROR_FIELDS: readonly SpaceErrorField[] = ['name', 'collection_id', 'description']

export interface ParsedSpaceApiError<TField extends string = SpaceErrorField> {
    field: TField | null
    code: string | null
    status: number | null
    message: string
    currentVersion: number | null
}

function matchErrorField<TField extends string>(attr: unknown, allowedFields: readonly TField[]): TField | null {
    if (typeof attr === 'string' && (allowedFields as readonly string[]).includes(attr)) {
        return attr as TField
    }
    return null
}

function extractErrorStatus(error: unknown, apiError: ApiError | null): number | null {
    if (apiError?.status !== undefined && apiError.status !== null) {
        return apiError.status
    }
    const rawStatus = (error as { status?: unknown } | null)?.status
    return typeof rawStatus === 'number' ? rawStatus : null
}

function extractErrorCode(error: unknown, apiError: ApiError | null): string | null {
    if (apiError?.code) {
        return apiError.code
    }
    const rawCode = (error as { code?: unknown } | null)?.code
    if (typeof rawCode === 'string') {
        return rawCode
    }
    const dataCode = (error as { data?: { code?: unknown } } | null)?.data?.code
    return typeof dataCode === 'string' ? dataCode : null
}

function extractErrorAttr(error: unknown, apiError: ApiError | null): unknown {
    if (apiError?.attr !== undefined && apiError.attr !== null) {
        return apiError.attr
    }
    const err = error as { attr?: unknown; data?: { attr?: unknown } } | null
    return err?.attr ?? err?.data?.attr
}

function extractCurrentVersion(error: unknown): number | null {
    const err = error as {
        extra?: { current_version?: unknown }
        data?: { extra?: { current_version?: unknown } }
    } | null
    const rawCurrentVersion = err?.extra?.current_version ?? err?.data?.extra?.current_version
    return typeof rawCurrentVersion === 'number' ? rawCurrentVersion : null
}

function extractErrorDetail(error: unknown, apiError: ApiError | null): string | null {
    if (apiError?.detail) {
        return apiError.detail
    }
    const dataDetail = (error as { data?: { detail?: unknown } } | null)?.data?.detail
    if (typeof dataDetail === 'string') {
        return dataDetail
    }
    return readableErrorMessage(error) ?? null
}

export function parseSpaceApiError<TField extends string = SpaceErrorField>(
    error: unknown,
    fallbackMessage: string,
    allowedFields: readonly TField[] = SPACE_ERROR_FIELDS as readonly TField[]
): ParsedSpaceApiError<TField> {
    const apiError = error instanceof ApiError ? error : null
    const status = extractErrorStatus(error, apiError)
    const code = extractErrorCode(error, apiError)
    const rawAttr = extractErrorAttr(error, apiError)
    const currentVersion = extractCurrentVersion(error)
    const detail = extractErrorDetail(error, apiError)

    if (status === 409 && code === 'folder_exists') {
        return {
            field: matchErrorField('name', allowedFields),
            code: 'folder_exists',
            status,
            message: detail || 'A collection with this name already exists. Choose another name.',
            currentVersion,
        }
    }

    if (status === 501 || code === 'not_implemented') {
        return {
            field: null,
            code: code ?? 'not_implemented',
            status,
            message: detail || 'Automatic space setup is not available yet.',
            currentVersion,
        }
    }

    return {
        field: matchErrorField(rawAttr, allowedFields),
        code,
        status,
        message: detail || fallbackMessage,
        currentVersion,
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
