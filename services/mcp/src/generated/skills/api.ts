/**
 * Auto-generated from the Django backend OpenAPI schema.
 * MCP service uses these Zod schemas for generated tool handlers.
 * To regenerate: hogli build:openapi
 *
 * PostHog API - MCP 12 enabled ops
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

export const LlmSkillsListParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const LlmSkillsListQueryParams = () => zod.object({
    category: zod
        .string()
        .optional()
        .describe(
            'Filter skills to this exact category. Pass \"scout\" for Signals scouts, or an empty string to return only uncategorized skills. Omit the parameter entirely to return skills of every category.'
        ),
    created_by_id: zod.number().optional().describe('Filter skills by the ID of the user who created them.'),
    limit: zod.number().optional().describe('Number of results to return per page.'),
    offset: zod.number().optional().describe('The initial index from which to return the results.'),
    owner_id: zod
        .number()
        .optional()
        .describe(
            'Filter skills by the ID of a user who owns them. Ownership is keyed on the logical skill, so this is stable across versions — unlike created_by_id, which tracks whoever published the latest version.'
        ),
    search: zod.string().optional().describe('Optional substring filter applied to skill names and descriptions.'),
})

export const LlmSkillsCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmSkillsCreateBodyNameMax = 64

export const llmSkillsCreateBodyDescriptionMax = 1024

export const llmSkillsCreateBodyLicenseMax = 255

export const llmSkillsCreateBodyCompatibilityMax = 500

export const llmSkillsCreateBodyOwnersMax = 25

export const llmSkillsCreateBodyFilesItemPathMax = 500

export const llmSkillsCreateBodyFilesItemContentTypeDefault = `text/plain`
export const llmSkillsCreateBodyFilesItemContentTypeMax = 100

export const llmSkillsCreateBodyVersionDescriptionMax = 400

export const LlmSkillsCreateBody = () => zod
    .object({
        name: zod
            .string()
            .max(llmSkillsCreateBodyNameMax)
            .describe(
                'Unique skill name. Lowercase letters, numbers, and hyphens only. Max 64 characters. Cannot be the name of a skill PostHog ships.'
            ),
        description: zod
            .string()
            .max(llmSkillsCreateBodyDescriptionMax)
            .describe('What this skill does and when to use it. Max 1024 characters.'),
        body: zod.string().describe('The SKILL.md instruction content (markdown).'),
        license: zod
            .string()
            .max(llmSkillsCreateBodyLicenseMax)
            .optional()
            .describe('License name or reference to a bundled license file.'),
        compatibility: zod
            .string()
            .max(llmSkillsCreateBodyCompatibilityMax)
            .optional()
            .describe('Environment requirements (intended product, system packages, network access, etc.).'),
        allowed_tools: zod
            .array(zod.string())
            .optional()
            .describe(
                'Tools the skill asks to use. Tool names cannot contain whitespace. A harness that reads the skill from a file (zip export, git marketplace, a content=full bundle) treats the list as pre-approved. A harness that loads the skill over MCP, including the default content=stub bundle, ignores the list until the user approves that grant.'
            ),
        metadata: zod.record(zod.string(), zod.unknown()).optional().describe('Arbitrary key-value metadata.'),
        owners: zod
            .array(zod.string())
            .max(llmSkillsCreateBodyOwnersMax)
            .optional()
            .describe(
                "User UUIDs to set as the skill's owners. Each must be a member of this project. Defaults to the creating user when omitted; pass an empty list to create with no owners."
            ),
        files: zod
            .array(
                zod.object({
                    path: zod
                        .string()
                        .max(llmSkillsCreateBodyFilesItemPathMax)
                        .describe(
                            "File path relative to skill root, e.g. 'scripts\/setup.sh' or 'references\/guide.md'."
                        ),
                    content: zod.string().describe('Text content of the file.'),
                    content_type: zod
                        .string()
                        .max(llmSkillsCreateBodyFilesItemContentTypeMax)
                        .default(llmSkillsCreateBodyFilesItemContentTypeDefault)
                        .describe('MIME type of the file content.'),
                })
            )
            .optional()
            .describe('Bundled files to include with the initial version (scripts, references, assets).'),
        version_description: zod
            .string()
            .max(llmSkillsCreateBodyVersionDescriptionMax)
            .optional()
            .describe(
                'Optional note on where this skill came from, such as written from scratch or ported from another skill. Stored on version 1 and shown in the version history.'
            ),
    })
    .describe('Create serializer — accepts bundled files and owners as write-only input on POST.')

/**
 * Mint the user's read-only marketplace credential (or rotate it) and return the install command.
 *
 * Per-user: rotating only ever invalidates this user's own credential, never a teammate's.
 */
export const LlmSkillsMarketplaceInstallCommandCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
})

export const llmSkillsMarketplaceInstallCommandCreateBodyRotateDefault = false

export const LlmSkillsMarketplaceInstallCommandCreateBody = () => zod.object({
    rotate: zod
        .boolean()
        .default(llmSkillsMarketplaceInstallCommandCreateBodyRotateDefault)
        .describe(
            "Roll the existing marketplace credential to issue a fresh token, replacing the old one (this invalidates any setup using the previous token). Ignored when no credential exists yet — the first call always mints one. Only affects this user's own credential."
        ),
})

export const llmSkillsNameRetrievePathSkillNameRegExp = new RegExp('^[^\/]+$')

export const LlmSkillsNameRetrieveParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    skill_name: zod.string().regex(llmSkillsNameRetrievePathSkillNameRegExp),
})

export const llmSkillsNameRetrieveQueryBodyOffsetMin = 0

export const LlmSkillsNameRetrieveQueryParams = () => zod.object({
    body_length: zod
        .number()
        .min(1)
        .optional()
        .describe(
            'Maximum number of characters of the body to return starting at body_offset. Omit to return the whole body from the offset onwards. When the slice stops before the end, body_next_offset is the offset to request next.'
        ),
    body_offset: zod
        .number()
        .min(llmSkillsNameRetrieveQueryBodyOffsetMin)
        .optional()
        .describe(
            'Zero-based character offset to start the returned body from. Use with body_length to page through a large body that a client would otherwise truncate. Compare the returned body length against body_total_length to detect truncation, then re-fetch from body_next_offset. Defaults to 0 (start of body).'
        ),
    version: zod
        .number()
        .min(1)
        .optional()
        .describe('Specific skill version to fetch. If omitted, the latest version is returned.'),
})

export const llmSkillsNamePartialUpdatePathSkillNameRegExp = new RegExp('^[^\/]+$')

export const LlmSkillsNamePartialUpdateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    skill_name: zod.string().regex(llmSkillsNamePartialUpdatePathSkillNameRegExp),
})

export const llmSkillsNamePartialUpdateBodyDescriptionMax = 1024

export const llmSkillsNamePartialUpdateBodyLicenseMax = 255

export const llmSkillsNamePartialUpdateBodyCompatibilityMax = 500

export const llmSkillsNamePartialUpdateBodyFilesItemPathMax = 500

export const llmSkillsNamePartialUpdateBodyFilesItemContentTypeDefault = `text/plain`
export const llmSkillsNamePartialUpdateBodyFilesItemContentTypeMax = 100

export const llmSkillsNamePartialUpdateBodyFileEditsItemPathMax = 500

export const llmSkillsNamePartialUpdateBodyOwnersMax = 25

export const llmSkillsNamePartialUpdateBodyVersionDescriptionMax = 400

export const LlmSkillsNamePartialUpdateBody = () => zod.object({
    body: zod
        .string()
        .optional()
        .describe(
            'Full skill body (SKILL.md instruction content) to publish as a new version. Mutually exclusive with edits.'
        ),
    edits: zod
        .array(
            zod.object({
                old: zod.string().describe('Text to find in the target content. Must match exactly once.'),
                new: zod.string().describe('Replacement text.'),
            })
        )
        .optional()
        .describe(
            "List of find\/replace operations to apply to the current skill body. Each edit's 'old' text must match exactly once. Edits are applied sequentially. Mutually exclusive with body."
        ),
    description: zod
        .string()
        .max(llmSkillsNamePartialUpdateBodyDescriptionMax)
        .optional()
        .describe('Updated description for the new version.'),
    license: zod
        .string()
        .max(llmSkillsNamePartialUpdateBodyLicenseMax)
        .optional()
        .describe('License name or reference.'),
    compatibility: zod
        .string()
        .max(llmSkillsNamePartialUpdateBodyCompatibilityMax)
        .optional()
        .describe('Environment requirements.'),
    allowed_tools: zod
        .array(zod.string())
        .optional()
        .describe(
            'Tools the skill asks to use. Tool names cannot contain whitespace. A harness that reads the skill from a file (zip export, git marketplace, a content=full bundle) treats the list as pre-approved. A harness that loads the skill over MCP, including the default content=stub bundle, ignores the list until the user approves that grant.'
        ),
    metadata: zod.record(zod.string(), zod.unknown()).optional().describe('Arbitrary key-value metadata.'),
    files: zod
        .array(
            zod.object({
                path: zod
                    .string()
                    .max(llmSkillsNamePartialUpdateBodyFilesItemPathMax)
                    .describe("File path relative to skill root, e.g. 'scripts\/setup.sh' or 'references\/guide.md'."),
                content: zod.string().describe('Text content of the file.'),
                content_type: zod
                    .string()
                    .max(llmSkillsNamePartialUpdateBodyFilesItemContentTypeMax)
                    .default(llmSkillsNamePartialUpdateBodyFilesItemContentTypeDefault)
                    .describe('MIME type of the file content.'),
            })
        )
        .optional()
        .describe(
            'Bundled files to include with this version. Replaces all files from the previous version. Mutually exclusive with file_edits.'
        ),
    file_edits: zod
        .array(
            zod.object({
                path: zod
                    .string()
                    .max(llmSkillsNamePartialUpdateBodyFileEditsItemPathMax)
                    .describe(
                        'Path of the bundled file to edit. Must match an existing file on the current skill version.'
                    ),
                edits: zod
                    .array(
                        zod.object({
                            old: zod.string().describe('Text to find in the target content. Must match exactly once.'),
                            new: zod.string().describe('Replacement text.'),
                        })
                    )
                    .describe("Sequential find\/replace operations to apply to this file's content."),
            })
        )
        .optional()
        .describe(
            "Per-file find\/replace updates. Each entry targets one existing file by path and applies sequential edits to its content. Non-targeted files carry forward unchanged. Cannot add, remove, or rename files — use 'files' for that. Mutually exclusive with files."
        ),
    owners: zod
        .array(zod.string())
        .max(llmSkillsNamePartialUpdateBodyOwnersMax)
        .optional()
        .describe(
            "Replace the skill's owners with these user UUIDs (each a member of this project). Omit to leave owners unchanged; pass an empty list to clear them. Owners are keyed on the logical skill, so setting them is independent of the version being published — a body edit alone never changes ownership."
        ),
    base_version: zod
        .number()
        .min(1)
        .optional()
        .describe(
            'Latest version you are editing from. Used for optimistic concurrency checks. Required when publishing content changes; optional for an owner-only update (when omitted, owners are replaced without a concurrency check).'
        ),
    version_description: zod
        .string()
        .max(llmSkillsNamePartialUpdateBodyVersionDescriptionMax)
        .optional()
        .describe('Optional note describing what changed in this version. Shown in the version history.'),
})

export const llmSkillsNameArchiveCreatePathSkillNameRegExp = new RegExp('^[^\/]+$')

export const LlmSkillsNameArchiveCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    skill_name: zod.string().regex(llmSkillsNameArchiveCreatePathSkillNameRegExp),
})

export const llmSkillsNameDuplicateCreatePathSkillNameRegExp = new RegExp('^[^\/]+$')

export const LlmSkillsNameDuplicateCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    skill_name: zod.string().regex(llmSkillsNameDuplicateCreatePathSkillNameRegExp),
})

export const llmSkillsNameDuplicateCreateBodyNewNameMax = 64

export const LlmSkillsNameDuplicateCreateBody = () => zod.object({
    new_name: zod
        .string()
        .max(llmSkillsNameDuplicateCreateBodyNewNameMax)
        .describe('Name for the duplicated skill. Must be unique, and cannot be the name of a skill PostHog ships.'),
})

export const llmSkillsNameFilesCreatePathSkillNameRegExp = new RegExp('^[^\/]+$')

export const LlmSkillsNameFilesCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    skill_name: zod.string().regex(llmSkillsNameFilesCreatePathSkillNameRegExp),
})

export const llmSkillsNameFilesCreateBodyPathMax = 500

export const llmSkillsNameFilesCreateBodyContentTypeDefault = `text/plain`
export const llmSkillsNameFilesCreateBodyContentTypeMax = 100

export const llmSkillsNameFilesCreateBodyVersionDescriptionMax = 400

export const LlmSkillsNameFilesCreateBody = () => zod.object({
    path: zod
        .string()
        .max(llmSkillsNameFilesCreateBodyPathMax)
        .describe("File path relative to skill root, e.g. 'scripts\/setup.sh' or 'references\/guide.md'."),
    content: zod.string().describe('Text content of the file.'),
    content_type: zod
        .string()
        .max(llmSkillsNameFilesCreateBodyContentTypeMax)
        .default(llmSkillsNameFilesCreateBodyContentTypeDefault)
        .describe('MIME type of the file content.'),
    base_version: zod
        .number()
        .min(1)
        .optional()
        .describe(
            'Latest version you are editing from. If provided, the request fails with 409 when another write has landed in the meantime.'
        ),
    version_description: zod
        .string()
        .max(llmSkillsNameFilesCreateBodyVersionDescriptionMax)
        .optional()
        .describe('Optional note describing what changed in this version. Shown in the version history.'),
})

export const llmSkillsNameFilesRenameCreatePathSkillNameRegExp = new RegExp('^[^\/]+$')

export const LlmSkillsNameFilesRenameCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    skill_name: zod.string().regex(llmSkillsNameFilesRenameCreatePathSkillNameRegExp),
})

export const llmSkillsNameFilesRenameCreateBodyOldPathMax = 500

export const llmSkillsNameFilesRenameCreateBodyNewPathMax = 500

export const llmSkillsNameFilesRenameCreateBodyVersionDescriptionMax = 400

export const LlmSkillsNameFilesRenameCreateBody = () => zod.object({
    old_path: zod.string().max(llmSkillsNameFilesRenameCreateBodyOldPathMax).describe('Current file path to rename.'),
    new_path: zod
        .string()
        .max(llmSkillsNameFilesRenameCreateBodyNewPathMax)
        .describe('New file path. Must not already exist in the skill.'),
    base_version: zod
        .number()
        .min(1)
        .optional()
        .describe(
            'Latest version you are editing from. If provided, the request fails with 409 when another write has landed in the meantime.'
        ),
    version_description: zod
        .string()
        .max(llmSkillsNameFilesRenameCreateBodyVersionDescriptionMax)
        .optional()
        .describe('Optional note describing what changed in this version. Shown in the version history.'),
})

export const llmSkillsNameFilesRetrievePathFilePathRegExp = new RegExp('^.+$')
export const llmSkillsNameFilesRetrievePathSkillNameRegExp = new RegExp('^[^\/]+$')

export const LlmSkillsNameFilesRetrieveParams = () => zod.object({
    file_path: zod.string().regex(llmSkillsNameFilesRetrievePathFilePathRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    skill_name: zod.string().regex(llmSkillsNameFilesRetrievePathSkillNameRegExp),
})

export const llmSkillsNameFilesRetrieveQueryContentOffsetMin = 0

export const LlmSkillsNameFilesRetrieveQueryParams = () => zod.object({
    content_length: zod
        .number()
        .min(1)
        .optional()
        .describe(
            'Maximum number of characters of the content to return starting at content_offset. Omit to return the whole file from the offset onwards. When the slice stops before the end, content_next_offset is the offset to request next.'
        ),
    content_offset: zod
        .number()
        .min(llmSkillsNameFilesRetrieveQueryContentOffsetMin)
        .optional()
        .describe(
            'Zero-based character offset to start the returned content from. Use with content_length to page through a large file that a client would otherwise truncate. Compare the returned content length against content_total_length to detect truncation, then re-fetch from content_next_offset. Defaults to 0 (start of file).'
        ),
    version: zod
        .number()
        .min(1)
        .optional()
        .describe('Specific skill version to fetch. If omitted, the latest version is returned.'),
})

export const llmSkillsNameFilesDestroyPathFilePathRegExp = new RegExp('^.+$')
export const llmSkillsNameFilesDestroyPathSkillNameRegExp = new RegExp('^[^\/]+$')

export const LlmSkillsNameFilesDestroyParams = () => zod.object({
    file_path: zod.string().regex(llmSkillsNameFilesDestroyPathFilePathRegExp),
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    skill_name: zod.string().regex(llmSkillsNameFilesDestroyPathSkillNameRegExp),
})

export const llmSkillsNameFilesDestroyQueryVersionDescriptionMax = 400

export const LlmSkillsNameFilesDestroyQueryParams = () => zod.object({
    base_version: zod
        .number()
        .min(1)
        .optional()
        .describe(
            'Latest version you are editing from. If provided, the request fails with 409 when another write has landed in the meantime.'
        ),
    version_description: zod
        .string()
        .max(llmSkillsNameFilesDestroyQueryVersionDescriptionMax)
        .optional()
        .describe('Optional note describing what changed in this version. Shown in the version history.'),
})

export const llmSkillsNameRenameCreatePathSkillNameRegExp = new RegExp('^[^\/]+$')

export const LlmSkillsNameRenameCreateParams = () => zod.object({
    project_id: zod
        .string()
        .describe(
            "Project ID of the project you're trying to access. To find the ID of the project, make a call to \/api\/projects\/."
        ),
    skill_name: zod.string().regex(llmSkillsNameRenameCreatePathSkillNameRegExp),
})

export const llmSkillsNameRenameCreateBodyNewNameMax = 64

export const LlmSkillsNameRenameCreateBody = () => zod.object({
    new_name: zod
        .string()
        .max(llmSkillsNameRenameCreateBodyNewNameMax)
        .describe(
            "New name for the skill. Must be unique in the project, cannot be the name of a skill PostHog ships, and must not start with 'signals-scout-' or 'review-hog-'."
        ),
})
