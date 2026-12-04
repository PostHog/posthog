/**
 * Auto-generated Zod validation schemas from the Django backend OpenAPI schema.
 * To modify these schemas, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

/**
 * ViewSet for managing external references to session recordings.
 * Supports creating issues in Linear, GitHub, and Gitlab from session replays.
 */
export const SessionRecordingExternalReferencesCreateBody = /* @__PURE__ */ zod
    .object({
        integration_id: zod.number(),
        config: zod.unknown(),
        session_recording_id: zod.string(),
    })
    .describe(
        "Serializer for linking session recordings to external issue trackers.\nReuses error tracking's integration infrastructure"
    )

/**
 * ViewSet for managing external references to session recordings.
 * Supports creating issues in Linear, GitHub, and Gitlab from session replays.
 */
export const SessionRecordingExternalReferencesUpdateBody = /* @__PURE__ */ zod
    .object({
        integration_id: zod.number(),
        config: zod.unknown(),
        session_recording_id: zod.string(),
    })
    .describe(
        "Serializer for linking session recordings to external issue trackers.\nReuses error tracking's integration infrastructure"
    )

/**
 * ViewSet for managing external references to session recordings.
 * Supports creating issues in Linear, GitHub, and Gitlab from session replays.
 */
export const SessionRecordingExternalReferencesPartialUpdateBody = /* @__PURE__ */ zod
    .object({
        integration_id: zod.number().optional(),
        config: zod.unknown().optional(),
        session_recording_id: zod.string().optional(),
    })
    .describe(
        "Serializer for linking session recordings to external issue trackers.\nReuses error tracking's integration infrastructure"
    )

export const sessionRecordingPlaylistsCreateBodyNameMax = 400

export const sessionRecordingPlaylistsCreateBodyDerivedNameMax = 400

export const SessionRecordingPlaylistsCreateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(sessionRecordingPlaylistsCreateBodyNameMax)
        .nullish()
        .describe('Human-readable name for the playlist.'),
    derived_name: zod.string().max(sessionRecordingPlaylistsCreateBodyDerivedNameMax).nullish(),
    description: zod.string().optional().describe("Optional description of the playlist's purpose or contents."),
    pinned: zod.boolean().optional().describe('Whether this playlist is pinned to the top of the list.'),
    deleted: zod.boolean().optional().describe('Set to true to soft-delete the playlist.'),
    filters: zod
        .unknown()
        .optional()
        .describe(
            "JSON object with recording filter criteria. Only used when type is 'filters'. Defines which recordings match this saved filter view. When updating a filters-type playlist, you must include the existing filters alongside any other changes — omitting filters will be treated as removing them."
        ),
    type: zod
        .union([
            zod.enum(['collection', 'filters']).describe('\* `collection` - Collection\n\* `filters` - Filters'),
            zod.null(),
        ])
        .optional()
        .describe(
            "Playlist type: 'collection' for manually curated recordings, 'filters' for saved filter views. Required on create, cannot be changed after.\n\n\* `collection` - Collection\n\* `filters` - Filters"
        ),
    _create_in_folder: zod.string().optional(),
    creation_method: zod
        .enum(['new', 'pin', 'duplicate'])
        .describe('\* `new` - new\n\* `pin` - pin\n\* `duplicate` - duplicate')
        .optional()
        .describe(
            'How the PostHog app created the playlist, for product analytics. Not stored.\n\n\* `new` - new\n\* `pin` - pin\n\* `duplicate` - duplicate'
        ),
})

export const sessionRecordingPlaylistsUpdateBodyNameMax = 400

export const sessionRecordingPlaylistsUpdateBodyDerivedNameMax = 400

export const SessionRecordingPlaylistsUpdateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(sessionRecordingPlaylistsUpdateBodyNameMax)
        .nullish()
        .describe('Human-readable name for the playlist.'),
    derived_name: zod.string().max(sessionRecordingPlaylistsUpdateBodyDerivedNameMax).nullish(),
    description: zod.string().optional().describe("Optional description of the playlist's purpose or contents."),
    pinned: zod.boolean().optional().describe('Whether this playlist is pinned to the top of the list.'),
    deleted: zod.boolean().optional().describe('Set to true to soft-delete the playlist.'),
    filters: zod
        .unknown()
        .optional()
        .describe(
            "JSON object with recording filter criteria. Only used when type is 'filters'. Defines which recordings match this saved filter view. When updating a filters-type playlist, you must include the existing filters alongside any other changes — omitting filters will be treated as removing them."
        ),
    type: zod
        .union([
            zod.enum(['collection', 'filters']).describe('\* `collection` - Collection\n\* `filters` - Filters'),
            zod.null(),
        ])
        .optional()
        .describe(
            "Playlist type: 'collection' for manually curated recordings, 'filters' for saved filter views. Required on create, cannot be changed after.\n\n\* `collection` - Collection\n\* `filters` - Filters"
        ),
    _create_in_folder: zod.string().optional(),
    creation_method: zod
        .enum(['new', 'pin', 'duplicate'])
        .describe('\* `new` - new\n\* `pin` - pin\n\* `duplicate` - duplicate')
        .optional()
        .describe(
            'How the PostHog app created the playlist, for product analytics. Not stored.\n\n\* `new` - new\n\* `pin` - pin\n\* `duplicate` - duplicate'
        ),
})

export const sessionRecordingPlaylistsPartialUpdateBodyNameMax = 400

export const sessionRecordingPlaylistsPartialUpdateBodyDerivedNameMax = 400

export const SessionRecordingPlaylistsPartialUpdateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(sessionRecordingPlaylistsPartialUpdateBodyNameMax)
        .nullish()
        .describe('Human-readable name for the playlist.'),
    derived_name: zod.string().max(sessionRecordingPlaylistsPartialUpdateBodyDerivedNameMax).nullish(),
    description: zod.string().optional().describe("Optional description of the playlist's purpose or contents."),
    pinned: zod.boolean().optional().describe('Whether this playlist is pinned to the top of the list.'),
    deleted: zod.boolean().optional().describe('Set to true to soft-delete the playlist.'),
    filters: zod
        .unknown()
        .optional()
        .describe(
            "JSON object with recording filter criteria. Only used when type is 'filters'. Defines which recordings match this saved filter view. When updating a filters-type playlist, you must include the existing filters alongside any other changes — omitting filters will be treated as removing them."
        ),
    type: zod
        .union([
            zod.enum(['collection', 'filters']).describe('\* `collection` - Collection\n\* `filters` - Filters'),
            zod.null(),
        ])
        .optional()
        .describe(
            "Playlist type: 'collection' for manually curated recordings, 'filters' for saved filter views. Required on create, cannot be changed after.\n\n\* `collection` - Collection\n\* `filters` - Filters"
        ),
    _create_in_folder: zod.string().optional(),
    creation_method: zod
        .enum(['new', 'pin', 'duplicate'])
        .describe('\* `new` - new\n\* `pin` - pin\n\* `duplicate` - duplicate')
        .optional()
        .describe(
            'How the PostHog app created the playlist, for product analytics. Not stored.\n\n\* `new` - new\n\* `pin` - pin\n\* `duplicate` - duplicate'
        ),
})

export const sessionRecordingPlaylistsRecordingsCreateBodyNameMax = 400

export const sessionRecordingPlaylistsRecordingsCreateBodyDerivedNameMax = 400

export const SessionRecordingPlaylistsRecordingsCreateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(sessionRecordingPlaylistsRecordingsCreateBodyNameMax)
        .nullish()
        .describe('Human-readable name for the playlist.'),
    derived_name: zod.string().max(sessionRecordingPlaylistsRecordingsCreateBodyDerivedNameMax).nullish(),
    description: zod.string().optional().describe("Optional description of the playlist's purpose or contents."),
    pinned: zod.boolean().optional().describe('Whether this playlist is pinned to the top of the list.'),
    deleted: zod.boolean().optional().describe('Set to true to soft-delete the playlist.'),
    filters: zod
        .unknown()
        .optional()
        .describe(
            "JSON object with recording filter criteria. Only used when type is 'filters'. Defines which recordings match this saved filter view. When updating a filters-type playlist, you must include the existing filters alongside any other changes — omitting filters will be treated as removing them."
        ),
    type: zod
        .union([
            zod.enum(['collection', 'filters']).describe('\* `collection` - Collection\n\* `filters` - Filters'),
            zod.null(),
        ])
        .optional()
        .describe(
            "Playlist type: 'collection' for manually curated recordings, 'filters' for saved filter views. Required on create, cannot be changed after.\n\n\* `collection` - Collection\n\* `filters` - Filters"
        ),
    _create_in_folder: zod.string().optional(),
    creation_method: zod
        .enum(['new', 'pin', 'duplicate'])
        .describe('\* `new` - new\n\* `pin` - pin\n\* `duplicate` - duplicate')
        .optional()
        .describe(
            'How the PostHog app created the playlist, for product analytics. Not stored.\n\n\* `new` - new\n\* `pin` - pin\n\* `duplicate` - duplicate'
        ),
})

export const SessionRecordingsUpdateBody = /* @__PURE__ */ zod.object({
    person: zod
        .object({
            id: zod.number().describe('Numeric person ID.'),
            name: zod.string().describe('Display name derived from person properties (email, name, or username).'),
            distinct_ids: zod.array(zod.string()),
            properties: zod
                .unknown()
                .optional()
                .describe('Key-value map of person properties set via $set and $set_once operations.'),
            created_at: zod.iso.datetime({ offset: true }).describe('When this person was first seen (ISO 8601).'),
            uuid: zod.uuid().describe('Unique identifier (UUID) for this person.'),
            last_seen_at: zod.iso
                .datetime({ offset: true })
                .nullable()
                .describe('Timestamp of the last event from this person, or null.'),
        })
        .optional(),
})

export const SessionRecordingsPartialUpdateBody = /* @__PURE__ */ zod.object({
    person: zod
        .object({
            id: zod.number().describe('Numeric person ID.'),
            name: zod.string().describe('Display name derived from person properties (email, name, or username).'),
            distinct_ids: zod.array(zod.string()),
            properties: zod
                .unknown()
                .optional()
                .describe('Key-value map of person properties set via $set and $set_once operations.'),
            created_at: zod.iso.datetime({ offset: true }).describe('When this person was first seen (ISO 8601).'),
            uuid: zod.uuid().describe('Unique identifier (UUID) for this person.'),
            last_seen_at: zod.iso
                .datetime({ offset: true })
                .nullable()
                .describe('Timestamp of the last event from this person, or null.'),
        })
        .optional(),
})

/**
 * Delete a batch of session recordings by session ID. Deletion is permanent and cannot be undone. IDs that don't match an existing recording are skipped and counted in `total_requested` but not `deleted_count`.
 */
export const sessionRecordingsBulkDeleteCreateBodySessionRecordingIdsMax = 100

export const SessionRecordingsBulkDeleteCreateBody = /* @__PURE__ */ zod.object({
    session_recording_ids: zod
        .array(zod.string())
        .min(1)
        .max(sessionRecordingsBulkDeleteCreateBodySessionRecordingIdsMax)
        .describe('Session IDs of the recordings to delete (max 100 per call).'),
    date_from: zod
        .string()
        .nullish()
        .describe(
            "Earliest start time of the recordings, as an ISO date or a relative offset like '-30d'. Providing this narrows the lookup and speeds up the request; defaults to the project's recording retention period."
        ),
})
