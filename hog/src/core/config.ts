import { dirname, join } from 'node:path'
import { z } from 'zod'

import { HostSchema } from '@/posthog/host'

import { HogError } from './errors'
import { JsonObject, parseJson } from './json'
import { confinedWritePath } from './paths'
import type { Runtime } from './runtime'

export const CONFIG_FILE = 'posthog.json'

// Where editors fetch the schema from. The file is generated from `PostHogConfig` and checked in.
export const SCHEMA_URL = 'https://raw.githubusercontent.com/PostHog/posthog/master/hog/posthog.schema.json'

export const ARTIFACT_KINDS = ['js', 'hermes', 'proguard', 'dsym', 'elf', 'jvm'] as const
export type ArtifactKind = (typeof ARTIFACT_KINDS)[number]

const Source = z
    .strictObject({
        path: z
            .string()
            .min(1)
            .describe('A folder or file to scan, relative to posthog.json. It must be inside the project.'),
        kind: z
            .enum(ARTIFACT_KINDS)
            .optional()
            .describe(
                'The artifact type. hog detects it from the files when this is not set. Set `jvm` on a folder of Java or Kotlin source files, which hog never detects, so it uploads source code only when asked to.'
            ),
        ignore: z.array(z.string()).optional().describe('Glob patterns of files to skip, relative to `path`.'),
        mapId: z
            .string()
            .min(1)
            .optional()
            .describe('ProGuard only: the map ID your Android build injected into the app.'),
    })
    .describe(
        'A place where the build writes artifacts with symbols, such as bundles and their sourcemaps, or a folder of Java or Kotlin source files.'
    )

const ErrorTracking = z
    .strictObject({
        release: z
            .strictObject({
                name: z.string().min(1).optional().describe('The release name, usually the app or service name.'),
                version: z
                    .string()
                    .min(1)
                    .optional()
                    .describe('The release version. hog uses the git commit when this is not set.'),
            })
            .optional()
            .describe('The release every uploaded symbol set belongs to.'),
        releaseMode: z
            .enum(['event', 'symbol-set'])
            .optional()
            .describe(
                'JavaScript only: put the release in the bundle (event, the default) or in the symbol set. --release-mode and HOG_RELEASE_MODE override it.'
            ),
        sources: z
            .array(Source)
            .optional()
            .describe('What `hog error-tracking inject`, `upload` and `process` scan when no path is passed.'),
    })
    .describe('Settings for `hog error-tracking`.')

export const TYPESCRIPT_SDKS = ['posthog-js', 'none'] as const
export type TypeScriptSdk = (typeof TYPESCRIPT_SDKS)[number]
export const GO_SDKS = ['posthog-go', 'posthog-go-v2'] as const
export type GoSdk = (typeof GO_SDKS)[number]
export const SCHEMA_SDKS = [...TYPESCRIPT_SDKS, ...GO_SDKS] as const
export type SchemaSdk = (typeof SCHEMA_SDKS)[number]

// Snake case, because posthog-cli writes and reads the same entries in `exp schema pull`.
const SchemaLanguage = z
    .strictObject({
        output_path: z.string().min(1).describe('Where the generated module goes, relative to posthog.json.'),
        sdk: z
            .enum(SCHEMA_SDKS)
            .optional()
            .describe(
                'The SDK the module wraps. TypeScript: `none` generates only the event types; without it, `posthog-js`. Go: `posthog-go` for 1.x or `posthog-go-v2` for 2.x; without it, hog reads the posthog-go version from go.mod.'
            ),
        schema_hash: z.string().optional().describe('The hash of the event definitions the module was generated from.'),
        updated_at: z.string().optional().describe('When the module was last generated.'),
        event_count: z.number().int().optional().describe('How many events the module types.'),
    })
    .describe('One generated SDK. `hog schema pull` writes it.')

export type SchemaLanguage = z.infer<typeof SchemaLanguage>

export const PostHogConfig = z
    .strictObject({
        $schema: z.string().optional().describe('The JSON schema for this file.'),
        host: HostSchema.meta({ format: 'uri' })
            .optional()
            .describe(
                'The PostHog host for this project, like https://eu.posthog.com. With projectId, it picks which of your hog logins commands in this folder use. `hog auth login` writes it, and other commands stop when your credentials are for another host. --host and HOG_HOST override it.'
            ),
        projectId: z
            .union([z.int().positive(), z.string().regex(/^\d+$/)])
            .optional()
            .describe(
                'The PostHog project ID, like the 2 in https://us.posthog.com/project/2. Each project keeps its own hog login, and this picks the one commands in this folder use. `hog auth login` writes it. HOG_PROJECT_ID overrides it. Never put a personal API key here.'
            ),
        errorTracking: ErrorTracking.optional(),
        cli: z
            .strictObject({
                noFail: z
                    .boolean()
                    .optional()
                    .describe('Exit with code 0 when a command fails, like --no-fail. HOG_NO_FAIL overrides it.'),
                telemetry: z
                    .boolean()
                    .optional()
                    .describe(
                        'false stops hog from sending anonymous usage data to PostHog for everyone working in this folder.'
                    ),
                updateCheck: z
                    .boolean()
                    .optional()
                    .describe(
                        'false stops every update check for everyone working in this folder, except the one `hog setup` runs. HOG_NO_UPDATE_CHECK does the same.'
                    ),
                rateLimit: z
                    .number()
                    .int()
                    .positive()
                    .optional()
                    .describe(
                        'The most requests hog sends per minute, like --rate-limit. HOG_RATE_LIMIT overrides it.'
                    ),
            })
            .optional()
            .describe('Defaults for global options. Flags and HOG_ environment variables override them.'),
        endpoints: z
            .strictObject({
                dir: z
                    .string()
                    .min(1)
                    .optional()
                    .describe(
                        'The folder of endpoint YAML files, relative to posthog.json. `hog endpoints pull` writes there, and `push` and `diff` read it when no path is passed.'
                    ),
            })
            .optional()
            .describe('Settings for `hog endpoints`.'),
        languages: z
            .record(z.string(), SchemaLanguage)
            .optional()
            .describe('The typed SDKs `hog schema pull` generates, by language. posthog-cli reads the same entries.'),
    })
    .describe('Settings for the PostHog CLI. Never put API keys here: use `hog auth login` or environment variables.')

export type PostHogConfig = z.infer<typeof PostHogConfig>

export interface LoadedConfig {
    path: string
    // Relative paths in the file resolve from this folder.
    root: string
    config: PostHogConfig
}

export interface ConfigProblem {
    path: string
    message: string
}

export function configSchema(): Record<string, unknown> {
    return { $id: SCHEMA_URL, ...z.toJSONSchema(PostHogConfig, { target: 'draft-2020-12' }) }
}

export async function findConfig(runtime: Runtime): Promise<string | undefined> {
    let folder = runtime.cwd()
    for (;;) {
        const candidate = join(folder, CONFIG_FILE)
        if (await runtime.exists(candidate)) {
            return candidate
        }
        const parent = dirname(folder)
        if ((await runtime.exists(join(folder, '.git'))) || parent === folder) {
            return undefined
        }
        folder = parent
    }
}

// Returns every problem with the file instead of the first, so `hog config check` can list them all.
export function validateConfig(contents: string): { config?: PostHogConfig; problems: ConfigProblem[] } {
    let raw: unknown
    try {
        raw = parseJson(contents, z.unknown(), { code: 'invalid_config' })
    } catch (error) {
        return { problems: [{ path: '', message: error instanceof Error ? error.message : String(error) }] }
    }
    const parsed = PostHogConfig.safeParse(raw)
    if (parsed.success) {
        return { config: parsed.data, problems: [] }
    }
    return {
        problems: parsed.error.issues.map((issue) => ({
            path: issue.path
                .map((part) => (typeof part === 'number' ? `[${part}]` : `.${String(part)}`))
                .join('')
                .replace(/^\./, ''),
            message: issue.message,
        })),
    }
}

export async function loadConfig(runtime: Runtime): Promise<LoadedConfig | undefined> {
    const path = await findConfig(runtime)
    if (path === undefined) {
        return undefined
    }
    const { config, problems } = validateConfig(await runtime.readFile(path))
    if (!config) {
        const [first] = problems
        throw new HogError(
            'invalid_config',
            `${path} is not valid: ${first?.path ? `${first.path}: ` : ''}${first?.message ?? 'unknown problem'}`,
            'Run `hog config check` to see every problem.'
        )
    }
    return { path, root: dirname(path), config }
}

export function configPathFor(runtime: Runtime, loaded: LoadedConfig | undefined): string {
    return loaded?.path ?? join(runtime.cwd(), CONFIG_FILE)
}

const DEFAULT_INDENT = 2
// The whitespace in front of the first indented line: the file's own indentation.
const INDENTATION = /^([ \t]+)\S/m

// Writes the file the way it was formatted, so a change shows up as the changed lines only.
function formatLike(original: string | undefined, raw: Record<string, unknown>): string {
    if (original === undefined) {
        return `${JSON.stringify(raw, null, DEFAULT_INDENT)}\n`
    }
    const indent = INDENTATION.exec(original)?.[1] ?? DEFAULT_INDENT
    return `${JSON.stringify(raw, null, indent)}${original.endsWith('\n') ? '\n' : ''}`
}

// Changes one part of posthog.json and keeps everything else as written: keys hog doesn't know,
// the key order and the file's indentation. Creates the file in the working folder when there is none.
export async function updateConfig(
    runtime: Runtime,
    loaded: LoadedConfig | undefined,
    change: (raw: Record<string, unknown>) => void
): Promise<string> {
    const path = configPathFor(runtime, loaded)
    const original = loaded ? await runtime.readFile(path) : undefined
    const raw =
        original === undefined
            ? { $schema: SCHEMA_URL }
            : parseJson(original, JsonObject, { code: 'invalid_config', context: `${path} is not valid.` })
    change(raw)

    const target = await confinedWritePath(runtime, dirname(path), path)
    if (target === undefined) {
        throw new HogError(
            'unsafe_config_path',
            `${path} links to a file outside its folder, so hog won't write there.`,
            'Replace the link with a posthog.json file, or remove it.'
        )
    }

    await runtime.writeFile(target, formatLike(original, raw))
    return path
}
