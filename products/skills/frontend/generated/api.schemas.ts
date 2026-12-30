/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
/**
 * * `official` - Official
 * * `verified` - Verified
 * * `community` - Community
 */
export type CommunitySkillTrustTierEnumApi =
    (typeof CommunitySkillTrustTierEnumApi)[keyof typeof CommunitySkillTrustTierEnumApi]

export const CommunitySkillTrustTierEnumApi = {
    Official: 'official',
    Verified: 'verified',
    Community: 'community',
} as const

/**
 * * `skill` - Skill
 * * `scout` - Scout
 */
export type CommunitySkillKindEnumApi = (typeof CommunitySkillKindEnumApi)[keyof typeof CommunitySkillKindEnumApi]

export const CommunitySkillKindEnumApi = {
    Skill: 'skill',
    Scout: 'scout',
} as const

/**
 * The scout settings a published scout travels with. Every field is optional. An omitted field
 * means the scout-create form's own default applies.
 */
export interface CommunitySkillScoutConfigApi {
    /**
     * How often the scout runs, in minutes. Ignored when run_cron_schedule is set.
     * @minimum 30
     * @maximum 43200
     */
    run_interval_minutes?: number
    /**
     * Five-field cron expression for the scout's schedule, which takes precedence over the interval.
     * @maxLength 100
     */
    run_cron_schedule?: string
    /** Whether the scout writes its reports to the inbox. False means it runs as a dry run. */
    emit?: boolean
    /**
     * Tags used to group the scout in the fleet.
     * @maxItems 10
     * @items.maxLength 50
     */
    tags?: string[]
}

/**
 * One declared variable of a templated skill — the schema a client renders a form from.
 */
export interface CommunitySkillTemplateVariableApi {
    /** Variable identifier, substituted for `{{ name }}` in the skill body. */
    name: string
    /** Human-readable question shown when collecting a value for this variable. */
    prompt: string
    /** Whether a value must be supplied at install time (otherwise it falls back to the default). */
    is_required: boolean
    /** Value used when none is supplied. Empty when the variable has no default. */
    default: string
}

/**
 * Arbitrary key-value metadata carried from the skill's frontmatter.
 */
export type CommunitySkillListApiMetadata = { [key: string]: unknown }

/**
 * List serializer that omits body and file manifest — progressive disclosure.
 */
export interface CommunitySkillListApi {
    readonly id: string
    /** Stable identifier matching the skill's directory in the community-skills repo. */
    readonly slug: string
    /** Display name of the skill. */
    readonly name: string
    /** What the skill does and when to use it. */
    readonly description: string
    /** License name or reference. */
    readonly license: string
    /** Environment requirements declared by the skill. */
    readonly compatibility: string
    /** Tools the skill asks to use. Surface these to the user before install. The list is a request, not a grant: a harness that loads the installed skill over MCP ignores it until the user approves that grant. */
    allowed_tools?: string[]
    /** Arbitrary key-value metadata carried from the skill's frontmatter. */
    metadata?: CommunitySkillListApiMetadata
    /** Free-form tags used for filtering and discovery. */
    tags?: string[]
    /** Moderation tier: 'official' (PostHog-authored), 'verified' (reviewed), or 'community'.
     *
     * * `official` - Official
     * * `verified` - Verified
     * * `community` - Community */
    trust_tier: CommunitySkillTrustTierEnumApi
    /** 'skill' installs into the project as a regular skill. 'scout' runs on a schedule, so it is set up through the scout form instead of being installed.
     *
     * * `skill` - Skill
     * * `scout` - Scout */
    kind: CommunitySkillKindEnumApi
    /** Schedule, emit posture and tags a scout travels with. Empty object for a skill. */
    scout_config: CommunitySkillScoutConfigApi
    /** GitHub handle (or name) of the contributor who published the skill. */
    readonly author_handle: string
    /** Link to the skill's source directory on GitHub. */
    readonly github_url: string
    /** Declared template variables, parsed from metadata. Non-empty marks this skill as a template: collect a value for each and pass them as `variables` when installing. */
    readonly template_variables: readonly CommunitySkillTemplateVariableApi[]
    /** Number of times this skill has been installed into a team. */
    readonly install_count: number
    /** Total number of upvotes this skill has received. */
    readonly vote_count: number
    /** Whether the requesting user has upvoted this skill. */
    readonly has_voted: boolean
    /**
     * When the skill was first published to the community repo.
     * @nullable
     */
    readonly published_at: string | null
    readonly created_at: string
    readonly updated_at: string
}

export interface PaginatedCommunitySkillListListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: CommunitySkillListApi[]
}

/**
 * Arbitrary key-value metadata carried from the skill's frontmatter.
 */
export type CommunitySkillApiMetadata = { [key: string]: unknown }

export interface CommunitySkillFileManifestApi {
    /** @maxLength 500 */
    path: string
    /** @maxLength 100 */
    content_type?: string
}

export interface CommunitySkillApi {
    readonly id: string
    /** Stable identifier matching the skill's directory in the community-skills repo. */
    readonly slug: string
    /** Display name of the skill. */
    readonly name: string
    /** What the skill does and when to use it. */
    readonly description: string
    /** The SKILL.md instruction content (markdown). */
    readonly body: string
    /** License name or reference. */
    readonly license: string
    /** Environment requirements declared by the skill. */
    readonly compatibility: string
    /** Tools the skill asks to use. Surface these to the user before install. The list is a request, not a grant: a harness that loads the installed skill over MCP ignores it until the user approves that grant. */
    allowed_tools?: string[]
    /** Arbitrary key-value metadata carried from the skill's frontmatter. */
    metadata?: CommunitySkillApiMetadata
    /** Free-form tags used for filtering and discovery. */
    tags?: string[]
    /** Moderation tier: 'official' (PostHog-authored), 'verified' (reviewed), or 'community'.
     *
     * * `official` - Official
     * * `verified` - Verified
     * * `community` - Community */
    trust_tier: CommunitySkillTrustTierEnumApi
    /** 'skill' installs into the project as a regular skill. 'scout' runs on a schedule, so it is set up through the scout form instead of being installed.
     *
     * * `skill` - Skill
     * * `scout` - Scout */
    kind: CommunitySkillKindEnumApi
    /** Schedule, emit posture and tags a scout travels with. Empty object for a skill. */
    scout_config: CommunitySkillScoutConfigApi
    /** GitHub handle (or name) of the contributor who published the skill. */
    readonly author_handle: string
    /** Link to the skill's source directory on GitHub. */
    readonly github_url: string
    /** Bundled files manifest — path and content_type only. File contents are copied in on install. */
    readonly files: readonly CommunitySkillFileManifestApi[]
    /** Declared template variables, parsed from metadata. Non-empty marks this skill as a template: collect a value for each and pass them as `variables` when installing. */
    readonly template_variables: readonly CommunitySkillTemplateVariableApi[]
    /** Number of times this skill has been installed into a team. */
    readonly install_count: number
    /** Total number of upvotes this skill has received. */
    readonly vote_count: number
    /** Whether the requesting user has upvoted this skill. */
    readonly has_voted: boolean
    /**
     * When the skill was first published to the community repo.
     * @nullable
     */
    readonly published_at: string | null
    readonly created_at: string
    readonly updated_at: string
}

/**
 * Values for a template skill's declared variables, as a {name: value} map. Required only when installing a template (see the skill's `template_variables`); ignored for non-template skills.
 */
export type CommunitySkillInstallApiVariables = { [key: string]: string }

export interface CommunitySkillInstallApi {
    /**
     * Name for the installed skill in your team. Defaults to the community skill's slug.
     * @maxLength 64
     */
    new_name?: string
    /** Values for a template skill's declared variables, as a {name: value} map. Required only when installing a template (see the skill's `template_variables`); ignored for non-template skills. */
    variables?: CommunitySkillInstallApiVariables
}

/**
 * Arbitrary key-value metadata.
 */
export type LLMSkillApiMetadata = { [key: string]: unknown }

/**
 * * `human` - Human
 * * `service_account` - Service account
 */
export type UserTypeEnumApi = (typeof UserTypeEnumApi)[keyof typeof UserTypeEnumApi]

export const UserTypeEnumApi = {
    Human: 'human',
    ServiceAccount: 'service_account',
} as const

/**
 * * `engineering` - Engineering
 * * `data` - Data
 * * `product` - Product Management
 * * `founder` - Founder
 * * `leadership` - Leadership
 * * `marketing` - Marketing
 * * `sales` - Sales / Success
 * * `student` - Student
 * * `other` - Other
 */
export type RoleAtOrganizationEnumApi = (typeof RoleAtOrganizationEnumApi)[keyof typeof RoleAtOrganizationEnumApi]

export const RoleAtOrganizationEnumApi = {
    Engineering: 'engineering',
    Data: 'data',
    Product: 'product',
    Founder: 'founder',
    Leadership: 'leadership',
    Marketing: 'marketing',
    Sales: 'sales',
    Student: 'student',
    Other: 'other',
} as const

export type BlankEnumApi = (typeof BlankEnumApi)[keyof typeof BlankEnumApi]

export const BlankEnumApi = {
    '': '',
} as const

/**
 * @nullable
 */
export type UserBasicApiHedgehogConfig = { [key: string]: unknown } | null

export interface UserBasicApi {
    readonly id: number
    readonly uuid: string
    /**
     * @maxLength 200
     * @nullable
     */
    distinct_id?: string | null
    /** Whether this user is a human or a service account.
     *
     * * `human` - Human
     * * `service_account` - Service account */
    readonly type: UserTypeEnumApi
    /** @maxLength 150 */
    first_name?: string
    /** @maxLength 150 */
    last_name?: string
    /** @maxLength 254 */
    email: string
    /** @nullable */
    is_email_verified?: boolean | null
    /** @nullable */
    readonly hedgehog_config: UserBasicApiHedgehogConfig
    role_at_organization?: RoleAtOrganizationEnumApi | BlankEnumApi | null
}

export interface LLMSkillFileManifestApi {
    /** @maxLength 500 */
    path: string
    /** @maxLength 100 */
    content_type?: string
    /** Number of lines in the file content. */
    line_count: number
    /** Number of characters in the file content. */
    char_count: number
    /**
     * Size of the file content in bytes. Null on rows written before digests were stamped.
     * @nullable
     */
    size: number | null
    /**
     * Hex SHA-256 of the file content. Null on rows written before digests were stamped.
     * @nullable
     */
    sha256: string | null
}

export interface LLMSkillOutlineEntryApi {
    /**
     * Markdown heading level (1-6).
     * @minimum 1
     * @maximum 6
     */
    level: number
    /** Heading text. */
    text: string
}

export interface LLMSkillSpecProblemApi {
    /** Stable machine-readable code for the problem, e.g. description_too_long or file_path_collides. */
    code: string
    /** What is wrong and what to change, written for the skill's author. */
    message: string
    /**
     * The bundled file the problem is about. Null when it is about the skill itself.
     * @nullable
     */
    file_path: string | null
}

export interface LLMSkillApi {
    readonly id: string
    /**
     * Unique skill name. Lowercase letters, numbers, and hyphens only. Max 64 characters.
     * @maxLength 64
     */
    name: string
    /**
     * What this skill does and when to use it.
     * @maxLength 4096
     */
    description: string
    /** Total length of the full body in characters, independent of any body_offset/body_length paging. Compare against the length of the returned body to detect a truncated response. */
    readonly body_total_length: number
    /**
     * When body_length paging stops before the end of the body, the character offset to request next (pass as body_offset). Null when the returned body reaches the end.
     * @nullable
     */
    readonly body_next_offset: number | null
    /** The SKILL.md instruction content (markdown). */
    body: string
    /**
     * License name or reference to a bundled license file.
     * @maxLength 255
     */
    license?: string
    /**
     * Environment requirements (intended product, system packages, network access, etc.).
     * @maxLength 500
     */
    compatibility?: string
    /** Tools the skill asks to use. Tool names cannot contain whitespace. A harness that reads the skill from a file (zip export, git marketplace, a content=full bundle) treats the list as pre-approved. A harness that loads the skill over MCP, including the default content=stub bundle, ignores the list until the user approves that grant. */
    allowed_tools?: string[]
    /** Arbitrary key-value metadata. */
    metadata?: LLMSkillApiMetadata
    /** Server-owned classification — set by the producing system (the Signals harness stamps "scout"), not writable via the API. Empty for an ordinary skill. Groups skills into their own surface (e.g. the Scouts tab) independently of the skill name. */
    readonly category: string
    /** Users who own this skill, seed-creator first. Ownership is keyed on the logical skill (not a version), so it's stable across edits. Prefer this over created_by to learn who to route reviews or questions to. Set via the owners field on create/update (a list of user UUIDs). Empty for scout sandbox fetches of skills that haven't opted into the report channel. */
    readonly owners: readonly UserBasicApi[]
    /** Bundled files manifest. Each entry carries path, content_type, and line/char counts — no content; fetch content via /llm_skills/name/{name}/files/{path}/. */
    readonly files: readonly LLMSkillFileManifestApi[]
    /** Flat list of markdown headings parsed from the skill body. Useful as a lightweight table of contents. */
    readonly outline: readonly LLMSkillOutlineEntryApi[]
    /** Why this skill is left out of the skills bundle and the plugin marketplace, as stable codes with author-facing messages. Empty when the skill packages cleanly. */
    readonly spec_problems: readonly LLMSkillSpecProblemApi[]
    readonly version: number
    /**
     * Optional note describing what changed in this version. Set when the version is published.
     * @nullable
     */
    readonly version_description: string | null
    readonly created_by: UserBasicApi
    readonly created_at: string
    readonly updated_at: string
    readonly deleted: boolean
    readonly is_latest: boolean
    readonly latest_version: number
    readonly version_count: number
    readonly first_version_created_at: string
}

/**
 * Values for a template skill's declared variables, as a {name: value} map. Required only when rendering a template (see the skill's `template_variables`); ignored for non-template skills.
 */
export type CommunitySkillRenderApiVariables = { [key: string]: string }

export interface CommunitySkillRenderApi {
    /** Values for a template skill's declared variables, as a {name: value} map. Required only when rendering a template (see the skill's `template_variables`); ignored for non-template skills. */
    variables?: CommunitySkillRenderApiVariables
}

/**
 * The {name: value} map the body was rendered with. Empty for a non-template skill.
 */
export type CommunitySkillRenderResponseApiVariableBindings = { [key: string]: string }

/**
 * A catalog entry with its template variables bound, for prefilling a create form. Nothing is
 * persisted by rendering — the caller submits the result through the product's own create path.
 */
export interface CommunitySkillRenderResponseApi {
    /** Slug of the rendered community skill. */
    slug: string
    /** Whether the rendered entry is a 'skill' or a 'scout'.
     *
     * * `skill` - Skill
     * * `scout` - Scout */
    kind: CommunitySkillKindEnumApi
    /** Display name of the community skill. */
    name: string
    /** What the skill does and when to use it. */
    description: string
    /** The SKILL.md instruction content, with template variables bound. */
    body: string
    /** Schedule, emit posture and tags to prefill a scout with. Empty object for a skill. */
    scout_config: CommunitySkillScoutConfigApi
    /** The {name: value} map the body was rendered with. Empty for a non-template skill. */
    variable_bindings: CommunitySkillRenderResponseApiVariableBindings
}

export interface CommunitySkillVoteResponseApi {
    /** Total upvotes after applying the toggle. */
    vote_count: number
    /** Whether the requesting user is now an upvoter. */
    has_voted: boolean
}

/**
 * Arbitrary key-value metadata.
 */
export type LLMSkillListApiMetadata = { [key: string]: unknown }

/**
 * List serializer that omits body and file manifest — progressive disclosure (Level 1).
 */
export interface LLMSkillListApi {
    readonly id: string
    /**
     * Unique skill name. Lowercase letters, numbers, and hyphens only. Max 64 characters.
     * @maxLength 64
     */
    name: string
    /**
     * What this skill does and when to use it.
     * @maxLength 4096
     */
    description: string
    /**
     * License name or reference to a bundled license file.
     * @maxLength 255
     */
    license?: string
    /**
     * Environment requirements (intended product, system packages, network access, etc.).
     * @maxLength 500
     */
    compatibility?: string
    /** Tools the skill asks to use. Tool names cannot contain whitespace. A harness that reads the skill from a file (zip export, git marketplace, a content=full bundle) treats the list as pre-approved. A harness that loads the skill over MCP, including the default content=stub bundle, ignores the list until the user approves that grant. */
    allowed_tools?: string[]
    /** Arbitrary key-value metadata. */
    metadata?: LLMSkillListApiMetadata
    /** Server-owned classification — set by the producing system (the Signals harness stamps "scout"), not writable via the API. Empty for an ordinary skill. Groups skills into their own surface (e.g. the Scouts tab) independently of the skill name. */
    readonly category: string
    /** Users who own this skill, seed-creator first. Ownership is keyed on the logical skill (not a version), so it's stable across edits. Prefer this over created_by to learn who to route reviews or questions to. Set via the owners field on create/update (a list of user UUIDs). Empty for scout sandbox fetches of skills that haven't opted into the report channel. */
    readonly owners: readonly UserBasicApi[]
    /** Flat list of markdown headings parsed from the skill body. Useful as a lightweight table of contents. */
    readonly outline: readonly LLMSkillOutlineEntryApi[]
    /** Why this skill is left out of the skills bundle and the plugin marketplace, as stable codes with author-facing messages. Empty when the skill packages cleanly. */
    readonly spec_problems: readonly LLMSkillSpecProblemApi[]
    readonly version: number
    /**
     * Optional note describing what changed in this version. Set when the version is published.
     * @nullable
     */
    readonly version_description: string | null
    readonly created_by: UserBasicApi
    readonly created_at: string
    readonly updated_at: string
    readonly deleted: boolean
    readonly is_latest: boolean
    readonly latest_version: number
    readonly version_count: number
    readonly first_version_created_at: string
}

export interface PaginatedLLMSkillListListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: LLMSkillListApi[]
}

/**
 * Arbitrary key-value metadata.
 */
export type LLMSkillCreateApiMetadata = { [key: string]: unknown }

export interface LLMSkillFileInputApi {
    /**
     * File path relative to skill root, e.g. 'scripts/setup.sh' or 'references/guide.md'.
     * @maxLength 500
     */
    path: string
    /** Text content of the file. */
    content: string
    /**
     * MIME type of the file content.
     * @maxLength 100
     */
    content_type?: string
}

/**
 * Create serializer — accepts bundled files and owners as write-only input on POST.
 */
export interface LLMSkillCreateApi {
    readonly id: string
    /**
     * Unique skill name. Lowercase letters, numbers, and hyphens only. Max 64 characters. Cannot be the name of a skill PostHog ships.
     * @maxLength 64
     */
    name: string
    /**
     * What this skill does and when to use it. Max 1024 characters.
     * @maxLength 1024
     */
    description: string
    /** Total length of the full body in characters, independent of any body_offset/body_length paging. Compare against the length of the returned body to detect a truncated response. */
    readonly body_total_length: number
    /**
     * When body_length paging stops before the end of the body, the character offset to request next (pass as body_offset). Null when the returned body reaches the end.
     * @nullable
     */
    readonly body_next_offset: number | null
    /** The SKILL.md instruction content (markdown). */
    body: string
    /**
     * License name or reference to a bundled license file.
     * @maxLength 255
     */
    license?: string
    /**
     * Environment requirements (intended product, system packages, network access, etc.).
     * @maxLength 500
     */
    compatibility?: string
    /** Tools the skill asks to use. Tool names cannot contain whitespace. A harness that reads the skill from a file (zip export, git marketplace, a content=full bundle) treats the list as pre-approved. A harness that loads the skill over MCP, including the default content=stub bundle, ignores the list until the user approves that grant. */
    allowed_tools?: string[]
    /** Arbitrary key-value metadata. */
    metadata?: LLMSkillCreateApiMetadata
    /** Server-owned classification — set by the producing system (the Signals harness stamps "scout"), not writable via the API. Empty for an ordinary skill. Groups skills into their own surface (e.g. the Scouts tab) independently of the skill name. */
    readonly category: string
    /**
     * User UUIDs to set as the skill's owners. Each must be a member of this project. Defaults to the creating user when omitted; pass an empty list to create with no owners.
     * @maxItems 25
     */
    owners?: string[]
    /** Bundled files to include with the initial version (scripts, references, assets). */
    files?: LLMSkillFileInputApi[]
    /** Flat list of markdown headings parsed from the skill body. Useful as a lightweight table of contents. */
    readonly outline: readonly LLMSkillOutlineEntryApi[]
    /** Why this skill is left out of the skills bundle and the plugin marketplace, as stable codes with author-facing messages. Empty when the skill packages cleanly. */
    readonly spec_problems: readonly LLMSkillSpecProblemApi[]
    readonly version: number
    /**
     * Optional note on where this skill came from, such as written from scratch or ported from another skill. Stored on version 1 and shown in the version history.
     * @maxLength 400
     */
    version_description?: string
    readonly created_by: UserBasicApi
    readonly created_at: string
    readonly updated_at: string
    readonly deleted: boolean
    readonly is_latest: boolean
    readonly latest_version: number
    readonly version_count: number
    readonly first_version_created_at: string
}

export interface LLMSkillNamedLookupRequestApi {
    /**
     * Candidate skill names to look up by exact name. Names that match no readable ordinary skill are ignored, so callers may pass every word of a request.
     * @minItems 1
     * @maxItems 1000
     * @items.maxLength 64
     */
    names: string[]
}

export interface LLMSkillNamedLookupResultApi {
    /** Unique skill name. */
    name: string
    /** What this skill does and when to use it. */
    description: string
}

export interface LLMSkillNamedLookupResponseApi {
    /** Number of skills found. */
    count: number
    /** The latest version of each readable ordinary skill whose name was passed, by name. */
    results: LLMSkillNamedLookupResultApi[]
}

export interface LLMSkillImportApi {
    /** A spec-compliant skill .zip (a SKILL.md plus optional bundled files under scripts/, references/, assets/). */
    file: string
}

export interface LLMSkillManifestResourceApi {
    /** Path of the file relative to the skill directory. SKILL.md for the rendered skill file. */
    path: string
    /**
     * Bare hex SHA-256 of the exact bytes served for this file, without a 'sha256:' prefix. Null on rows written before digests were stamped.
     * @nullable
     */
    sha256: string | null
    /**
     * Byte length of the exact bytes served for this file, encoded as UTF-8. Null on rows written before digests were stamped.
     * @nullable
     */
    size: number | null
    /** MIME type of the file, e.g. text/markdown. */
    content_type: string
}

/**
 * * `too_many_files` - Too many files
 * * `too_large` - Too large
 * * `digest_missing` - Digest missing
 * * `spec_problems` - Spec problems
 */
export type SkillUnservableReasonEnumApi =
    (typeof SkillUnservableReasonEnumApi)[keyof typeof SkillUnservableReasonEnumApi]

export const SkillUnservableReasonEnumApi = {
    TooManyFiles: 'too_many_files',
    TooLarge: 'too_large',
    DigestMissing: 'digest_missing',
    SpecProblems: 'spec_problems',
} as const

export type LLMSkillManifestApiFrontmatterMetadata = { [key: string]: string }

/**
 * The frontmatter of the served SKILL.md as a JSON object, equal to the frontmatter field of the skill-md endpoint for the same version.
 */
export type LLMSkillManifestApiFrontmatter = {
    name: string
    description: string
    license?: string
    compatibility?: string
    metadata: LLMSkillManifestApiFrontmatterMetadata
    'allowed-tools'?: string
}

export interface LLMSkillManifestApi {
    /** Name of the skill, which is also its directory name. */
    name: string
    /** Version of the skill that this manifest describes. */
    version: number
    /** The frontmatter of the served SKILL.md as a JSON object, equal to the frontmatter field of the skill-md endpoint for the same version. */
    frontmatter: LLMSkillManifestApiFrontmatter
    /** Every file of the skill exactly once: SKILL.md first, then the bundled files sorted by path. */
    resources: LLMSkillManifestResourceApi[]
    /** Number of entries in resources, SKILL.md included. */
    file_count: number
    /** Sum of every resource size in bytes. A resource with a null size counts as zero. */
    total_size: number
    /** Whether an MCP server may serve this skill. False when unservable_reasons is not empty. */
    servable: boolean
    /** Why the skill must not be served, one code per reason. too_many_files: more than 512 files. too_large: more than 16777216 bytes in total. digest_missing: a stored digest or size is null. spec_problems: the skill fails the Agent Skills spec check, see spec_problems on the skill. */
    unservable_reasons: SkillUnservableReasonEnumApi[]
}

export interface PaginatedLLMSkillManifestListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: LLMSkillManifestApi[]
}

/**
 * * `absent` - absent
 * * `exists` - exists
 * * `created` - created
 * * `rotated` - rotated
 */
export type LLMSkillMarketplaceCommandStatusEnumApi =
    (typeof LLMSkillMarketplaceCommandStatusEnumApi)[keyof typeof LLMSkillMarketplaceCommandStatusEnumApi]

export const LLMSkillMarketplaceCommandStatusEnumApi = {
    Absent: 'absent',
    Exists: 'exists',
    Created: 'created',
    Rotated: 'rotated',
} as const

export interface LLMSkillMarketplaceCommandApi {
    /** absent: no credential yet. exists: one already exists (no token returned). created: a new credential was just minted. rotated: the existing credential was rolled.
     *
     * * `absent` - absent
     * * `exists` - exists
     * * `created` - created
     * * `rotated` - rotated */
    status: LLMSkillMarketplaceCommandStatusEnumApi
    /** Whether this user already has a marketplace credential for the team's skill store. */
    connected: boolean
    /** The plugin name the command installs (Claude Code and Codex). */
    plugin_name: string
    /** The marketplace name, used by the Codex install command. */
    marketplace_name: string
    /** Label of this user's marketplace credential (a scoped Personal API Key). */
    label: string
    /** The marketplace git repository URL, with no credential embedded. */
    repo_url: string
    /**
     * Claude Code: ready-to-paste `/plugin marketplace add` command with the live token embedded. Returned only when a token was just issued (status created/rotated); null otherwise.
     * @nullable
     */
    command: string | null
    /** Claude Code install command with a YOUR_PHS_TOKEN placeholder instead of a live token; always present. */
    command_template: string
    /**
     * OpenAI Codex: two-line `codex plugin marketplace add` + `codex plugin add` command with the live token embedded. Returned only when a token was just issued (status created/rotated); null otherwise.
     * @nullable
     */
    codex_command: string | null
    /** Codex install command with a YOUR_PHS_TOKEN placeholder instead of a live token; always present. */
    codex_command_template: string
    /**
     * The raw read-only `phx_` credential. Returned once, only when minted or rotated; it cannot be retrieved again afterwards.
     * @nullable
     */
    token: string | null
    /**
     * Masked preview of the existing credential (e.g. phx_...abcd).
     * @nullable
     */
    mask_value: string | null
    /**
     * When the credential was created.
     * @nullable
     */
    created_at: string | null
    /**
     * When the credential was last rotated.
     * @nullable
     */
    last_rolled_at: string | null
}

export interface LLMSkillMarketplaceIssueApi {
    /** Roll the existing marketplace credential to issue a fresh token, replacing the old one (this invalidates any setup using the previous token). Ignored when no credential exists yet — the first call always mints one. Only affects this user's own credential. */
    rotate?: boolean
}

/**
 * Arbitrary key-value metadata.
 */
export type PatchedLLMSkillPublishApiMetadata = { [key: string]: unknown }

export interface LLMSkillEditOperationApi {
    /** Text to find in the target content. Must match exactly once. */
    old: string
    /** Replacement text. */
    new: string
}

export interface LLMSkillFileEditApi {
    /**
     * Path of the bundled file to edit. Must match an existing file on the current skill version.
     * @maxLength 500
     */
    path: string
    /** Sequential find/replace operations to apply to this file's content. */
    edits: LLMSkillEditOperationApi[]
}

export interface PatchedLLMSkillPublishApi {
    /** Full skill body (SKILL.md instruction content) to publish as a new version. Mutually exclusive with edits. */
    body?: string
    /** List of find/replace operations to apply to the current skill body. Each edit's 'old' text must match exactly once. Edits are applied sequentially. Mutually exclusive with body. */
    edits?: LLMSkillEditOperationApi[]
    /**
     * Updated description for the new version.
     * @maxLength 1024
     */
    description?: string
    /**
     * License name or reference.
     * @maxLength 255
     */
    license?: string
    /**
     * Environment requirements.
     * @maxLength 500
     */
    compatibility?: string
    /** Tools the skill asks to use. Tool names cannot contain whitespace. A harness that reads the skill from a file (zip export, git marketplace, a content=full bundle) treats the list as pre-approved. A harness that loads the skill over MCP, including the default content=stub bundle, ignores the list until the user approves that grant. */
    allowed_tools?: string[]
    /** Arbitrary key-value metadata. */
    metadata?: PatchedLLMSkillPublishApiMetadata
    /** Bundled files to include with this version. Replaces all files from the previous version. Mutually exclusive with file_edits. */
    files?: LLMSkillFileInputApi[]
    /** Per-file find/replace updates. Each entry targets one existing file by path and applies sequential edits to its content. Non-targeted files carry forward unchanged. Cannot add, remove, or rename files — use 'files' for that. Mutually exclusive with files. */
    file_edits?: LLMSkillFileEditApi[]
    /**
     * Replace the skill's owners with these user UUIDs (each a member of this project). Omit to leave owners unchanged; pass an empty list to clear them. Owners are keyed on the logical skill, so setting them is independent of the version being published — a body edit alone never changes ownership.
     * @maxItems 25
     */
    owners?: string[]
    /**
     * Latest version you are editing from. Used for optimistic concurrency checks. Required when publishing content changes; optional for an owner-only update (when omitted, owners are replaced without a concurrency check).
     * @minimum 1
     */
    base_version?: number
    /**
     * Optional note describing what changed in this version. Shown in the version history.
     * @maxLength 400
     */
    version_description?: string
}

export interface LLMSkillDuplicateApi {
    /**
     * Name for the duplicated skill. Must be unique, and cannot be the name of a skill PostHog ships.
     * @maxLength 64
     */
    new_name: string
}

export interface LLMSkillFileCreateApi {
    /**
     * File path relative to skill root, e.g. 'scripts/setup.sh' or 'references/guide.md'.
     * @maxLength 500
     */
    path: string
    /** Text content of the file. */
    content: string
    /**
     * MIME type of the file content.
     * @maxLength 100
     */
    content_type?: string
    /**
     * Latest version you are editing from. If provided, the request fails with 409 when another write has landed in the meantime.
     * @minimum 1
     */
    base_version?: number
    /**
     * Optional note describing what changed in this version. Shown in the version history.
     * @maxLength 400
     */
    version_description?: string
}

export interface LLMSkillFileRenameApi {
    /**
     * Current file path to rename.
     * @maxLength 500
     */
    old_path: string
    /**
     * New file path. Must not already exist in the skill.
     * @maxLength 500
     */
    new_path: string
    /**
     * Latest version you are editing from. If provided, the request fails with 409 when another write has landed in the meantime.
     * @minimum 1
     */
    base_version?: number
    /**
     * Optional note describing what changed in this version. Shown in the version history.
     * @maxLength 400
     */
    version_description?: string
}

export interface LLMSkillFileApi {
    /** @maxLength 500 */
    path: string
    /** @maxLength 100 */
    content_type?: string
    /** Total length of the full file content in characters, independent of any content_offset/content_length paging. Compare against the length of the returned content to detect a truncated response. */
    readonly content_total_length: number
    /**
     * When content_length paging stops before the end of the file, the character offset to request next (pass as content_offset). Null when the returned content reaches the end.
     * @nullable
     */
    readonly content_next_offset: number | null
    content: string
}

export interface LLMSkillPublishToCommunityApi {
    /** Immutable ID of the skill version that the publisher reviewed. */
    expected_skill_id: string
    /**
     * Skill version that the publisher reviewed. The request returns 409 if the latest version changed.
     * @minimum 1
     */
    expected_version: number
    /**
     * Category of the skill the publisher reviewed. Registering a skill as a scout changes its category without raising its version, so the version alone would let a skill reviewed as an ordinary one publish as a scout. The request returns 409 if the category changed. Omit it to skip that check.
     * @maxLength 64
     */
    expected_category?: string
    /** Schedule, emit posture and tags to publish alongside a scout, so it arrives in another project with its cadence intact. Rejected for a skill that is not a scout. */
    scout_config?: CommunitySkillScoutConfigApi
    /** Human-friendly display name for the community listing. Defaults to a title-cased skill slug. Must be a single line: it is used as the pull request title and commit message. */
    display_name?: string
    /**
     * Tags used for filtering and discovery in the marketplace, e.g. ['web-analytics', 'triage'].
     * @items.maxLength 64
     */
    tags?: string[]
    /** The publisher's GitHub username, used for public attribution on the listing and PR. Optional, and self-reported: it is not verified against the publisher's PostHog account. */
    author_handle?: string
}

export interface CommunitySkillPublishResultApi {
    /** URL of the pull request opened in the community-skills repo for maintainer review. */
    pr_url: string
    /** Number of the opened pull request. */
    pr_number: number
    /** Name of the branch created in the community-skills repo. */
    branch: string
}

export interface LLMSkillPublishConflictApi {
    /** Reason that the reviewed skill version can no longer be published. */
    detail: string
}

export interface LLMSkillRenameApi {
    /**
     * New name for the skill. Must be unique in the project, cannot be the name of a skill PostHog ships, and must not start with 'signals-scout-' or 'review-hog-'.
     * @maxLength 64
     */
    new_name: string
}

export type LLMSkillMarkdownApiFrontmatterMetadata = { [key: string]: string }

/**
 * The frontmatter block of content as a JSON object. Equal to yaml.safe_load of that block, so a listing can carry the same fields the file carries.
 */
export type LLMSkillMarkdownApiFrontmatter = {
    name: string
    description: string
    license?: string
    compatibility?: string
    metadata: LLMSkillMarkdownApiFrontmatterMetadata
    'allowed-tools'?: string
}

export interface LLMSkillMarkdownApi {
    /** Name of the skill, which is also its directory name. */
    name: string
    /** Version of the skill that this SKILL.md was rendered from. */
    version: number
    /** The complete SKILL.md file: the YAML frontmatter block, a blank line, then the skill body. Serve these bytes as the file; a digest must be taken over this exact string. */
    content: string
    /** The frontmatter block of content as a JSON object. Equal to yaml.safe_load of that block, so a listing can carry the same fields the file carries. */
    frontmatter: LLMSkillMarkdownApiFrontmatter
}

export interface LLMSkillVersionSummaryApi {
    readonly id: string
    readonly version: number
    /** @nullable */
    readonly version_description: string | null
    readonly created_by: UserBasicApi
    readonly created_at: string
    readonly is_latest: boolean
}

export interface LLMSkillResolveResponseApi {
    skill: LLMSkillApi
    versions: LLMSkillVersionSummaryApi[]
    has_more: boolean
}

/**
 * * `name` - name
 * * `description` - description
 * * `body` - body
 * * `file_path` - file_path
 * * `file_content` - file_content
 */
export type MatchedFieldEnumApi = (typeof MatchedFieldEnumApi)[keyof typeof MatchedFieldEnumApi]

export const MatchedFieldEnumApi = {
    Name: 'name',
    Description: 'description',
    Body: 'body',
    FilePath: 'file_path',
    FileContent: 'file_content',
} as const

export interface LLMSkillSearchMatchApi {
    /** Skill field that matched the search query.
     *
     * * `name` - name
     * * `description` - description
     * * `body` - body
     * * `file_path` - file_path
     * * `file_content` - file_content */
    matched_field: MatchedFieldEnumApi
    /** Skill-relative file path for body or bundled-file matches. Omitted for name and description matches. */
    path?: string
    /**
     * One-based line containing the match when the result came from a body or bundled file.
     * @minimum 1
     */
    line?: number
    /** Short excerpt showing why this skill matched. */
    excerpt: string
}

export interface LLMSkillSearchResultApi {
    /** Unique skill name. */
    name: string
    /** What this skill does and when to use it. */
    description: string
    /**
     * Relevance score used to rank this result. Higher scores are more relevant.
     * @minimum 1
     */
    score: number
    /** Up to two locations that matched the search query, ordered by field relevance. */
    matches: LLMSkillSearchMatchApi[]
}

export interface LLMSkillSearchResponseApi {
    /** Number of matching skills returned, capped at 10. */
    count: number
    /** Matching ordinary skills in relevance order. */
    results: LLMSkillSearchResultApi[]
}

export interface LLMSkillSearchErrorApi {
    /** Explanation of why the skill search could not complete. */
    detail: string
}

export type CommunitySkillsListParams = {
    /**
     * Filter to skills or to scouts. Omit to return both.
     *
     * * `skill` - Skill
     * * `scout` - Scout
     * @minLength 1
     */
    kind?: CommunitySkillsListKind
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Sort key. Defaults to most-installed first.
     *
     * * `-created_at` - -created_at
     * * `-install_count` - -install_count
     * * `-name` - -name
     * * `-published_at` - -published_at
     * * `-vote_count` - -vote_count
     * * `created_at` - created_at
     * * `install_count` - install_count
     * * `name` - name
     * * `published_at` - published_at
     * * `vote_count` - vote_count
     * @minLength 1
     */
    order_by?: string
    /**
     * Substring filter on skill names and descriptions; also matches a tag exactly (case-insensitive).
     */
    search?: string
    /**
     * Return only skills carrying this exact tag (case-insensitive).
     */
    tag?: string
    /**
     * Filter to a single moderation tier.
     *
     * * `official` - Official
     * * `verified` - Verified
     * * `community` - Community
     * @minLength 1
     */
    trust_tier?: CommunitySkillsListTrustTier
}

export type CommunitySkillsListKind = (typeof CommunitySkillsListKind)[keyof typeof CommunitySkillsListKind]

export const CommunitySkillsListKind = {
    Skill: 'skill',
    Scout: 'scout',
} as const

export type CommunitySkillsListTrustTier =
    (typeof CommunitySkillsListTrustTier)[keyof typeof CommunitySkillsListTrustTier]

export const CommunitySkillsListTrustTier = {
    Official: 'official',
    Verified: 'verified',
    Community: 'community',
} as const

export type LlmSkillsListParams = {
    /**
     * Filter skills to this exact category. Pass "scout" for Signals scouts, or an empty string to return only uncategorized skills. Omit the parameter entirely to return skills of every category.
     */
    category?: string
    /**
     * Filter skills by the ID of the user who created them.
     */
    created_by_id?: number
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Filter skills by the ID of a user who owns them. Ownership is keyed on the logical skill, so this is stable across versions — unlike created_by_id, which tracks whoever published the latest version.
     */
    owner_id?: number
    /**
     * Optional substring filter applied to skill names and descriptions.
     */
    search?: string
}

export type LlmSkillsBundleRetrieveParams = {
    /**
     * What each skill directory in the zip contains. 'stub' (default) writes a SKILL.md with the name, description and instructions to fetch the skill over the PostHog MCP when it is invoked. 'full' writes the rendered SKILL.md, every bundled file and the Codex sidecar.
     *
     * * `stub` - stub
     * * `full` - full
     * @minLength 1
     */
    content?: LlmSkillsBundleRetrieveContent
    /**
     * Maximum number of skills in the zip, newest first; default 50, at most 100. Every skill in the zip costs the agent prompt context on each turn, so pick what the harness can usefully carry. Skills past the limit are reported in X-Skills-Dropped.
     * @minimum 1
     * @maximum 100
     */
    limit?: number
}

export type LlmSkillsBundleRetrieveContent =
    (typeof LlmSkillsBundleRetrieveContent)[keyof typeof LlmSkillsBundleRetrieveContent]

export const LlmSkillsBundleRetrieveContent = {
    Stub: 'stub',
    Full: 'full',
} as const

export type LlmSkillsManifestsListParams = {
    /**
     * Filter skills to this exact category. Pass "scout" for Signals scouts, or an empty string to return only uncategorized skills. Omit the parameter entirely to return skills of every category.
     */
    category?: string
    /**
     * Filter skills by the ID of the user who created them.
     */
    created_by_id?: number
    /**
     * Leave out skills in this exact category, e.g. "scout" to skip Signals scouts. An empty string leaves out uncategorized skills.
     */
    exclude_category?: string
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Filter skills by the ID of a user who owns them. Ownership is keyed on the logical skill, so this is stable across versions — unlike created_by_id, which tracks whoever published the latest version.
     */
    owner_id?: number
    /**
     * Optional substring filter applied to skill names and descriptions.
     */
    search?: string
}

export type LlmSkillsNameRetrieveParams = {
    /**
     * Maximum number of characters of the body to return starting at body_offset. Omit to return the whole body from the offset onwards. When the slice stops before the end, body_next_offset is the offset to request next.
     * @minimum 1
     */
    body_length?: number
    /**
     * Zero-based character offset to start the returned body from. Use with body_length to page through a large body that a client would otherwise truncate. Compare the returned body length against body_total_length to detect truncation, then re-fetch from body_next_offset. Defaults to 0 (start of body).
     * @minimum 0
     */
    body_offset?: number
    /**
     * Specific skill version to fetch. If omitted, the latest version is returned.
     * @minimum 1
     */
    version?: number
}

export type LlmSkillsNameExportRetrieveParams = {
    /**
     * Specific skill version to fetch. If omitted, the latest version is returned.
     * @minimum 1
     */
    version?: number
}

export type LlmSkillsNameFilesRetrieveParams = {
    /**
     * Maximum number of characters of the content to return starting at content_offset. Omit to return the whole file from the offset onwards. When the slice stops before the end, content_next_offset is the offset to request next.
     * @minimum 1
     */
    content_length?: number
    /**
     * Zero-based character offset to start the returned content from. Use with content_length to page through a large file that a client would otherwise truncate. Compare the returned content length against content_total_length to detect truncation, then re-fetch from content_next_offset. Defaults to 0 (start of file).
     * @minimum 0
     */
    content_offset?: number
    /**
     * Specific skill version to fetch. If omitted, the latest version is returned.
     * @minimum 1
     */
    version?: number
}

export type LlmSkillsNameFilesDestroyParams = {
    /**
     * Latest version you are editing from. If provided, the request fails with 409 when another write has landed in the meantime.
     * @minimum 1
     */
    base_version?: number
    /**
     * Optional note describing what changed in this version. Shown in the version history.
     * @maxLength 400
     */
    version_description?: string
}

export type LlmSkillsNameManifestRetrieveParams = {
    /**
     * Specific skill version to fetch. If omitted, the latest version is returned.
     * @minimum 1
     */
    version?: number
}

export type LlmSkillsNameSkillMdRetrieveParams = {
    /**
     * Specific skill version to fetch. If omitted, the latest version is returned.
     * @minimum 1
     */
    version?: number
}

export type LlmSkillsResolveNameRetrieveParams = {
    /**
     * Return versions older than this version number. Mutually exclusive with offset.
     * @minimum 1
     */
    before_version?: number
    /**
     * Maximum number of versions to return per page (1-100).
     * @minimum 1
     * @maximum 100
     */
    limit?: number
    /**
     * Zero-based offset into version history for pagination. Mutually exclusive with before_version.
     * @minimum 0
     */
    offset?: number
    /**
     * Specific skill version to fetch. If omitted, the latest version is returned.
     * @minimum 1
     */
    version?: number
    /**
     * Exact skill version UUID to resolve.
     */
    version_id?: string
}

export type LlmSkillsSearchRetrieveParams = {
    /**
     * Case-insensitive text to search for in ordinary skills. Names, descriptions, and file paths match any substring. Bodies and Markdown file contents match whole words and word prefixes.
     * @minLength 1
     * @maxLength 200
     */
    query: string
}
