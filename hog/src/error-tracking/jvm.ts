import { existsSync, mkdirSync, readdirSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { basename, join, relative, resolve } from 'node:path'

import type { Context } from '@/core/context'
import { HogError } from '@/core/errors'
import { plural } from '@/core/text'

import { isIgnored, JVM_BUNDLE_EXTENSION, type Root, walk } from './discover'
import type { Skip } from './session'
import { MAX_FILE_SIZE } from './upload'
import { commandWorker, type JvmRead } from './worker'

// The file the PostHog JVM SDKs read from the classpath. It holds the ID they send as `map_id` on
// each stack frame, and the ID of the build's release, which the server SDK sends as `$release_id`
// on each exception. posthog-android uses the same file and map ID key.
export const META_PROPERTIES_FILE = 'posthog-meta.properties'
const MAP_ID_PROPERTY = 'io.posthog.proguard.mapid'
const RELEASE_ID_PROPERTY = 'io.posthog.release.id'

const SOURCE_EXTENSIONS = ['.java', '.kt'] as const

// Folders that build tools fill with build output. A build tool puts them next to the module's
// `src` folder or build file. A package folder with the same name (`com/acme/build`) has neither
// next to it, so it is kept.
const BUILD_OUTPUT_FOLDERS = new Set(['build', 'target', 'out'])
const MODULE_MARKERS = [
    'src',
    'pom.xml',
    'build.gradle',
    'build.gradle.kts',
    'settings.gradle',
    'settings.gradle.kts',
    'build.sbt',
    'build.xml',
] as const

// Test source sets, skipped when their parent folder is `src`. No production stack frame points at
// test code, and a test class can share a package and file name with a production class.
function isTestSourceSet(name: string): boolean {
    return name === 'test' || name === 'testFixtures' || name.endsWith('Test')
}

const BYTES_PER_MB = 1024 * 1024

const SOURCE_FOLDERS_HINT = 'Pass the folders that hold your .java and .kt files, such as src/main/java.'
const SMALLER_BUNDLE_HINT = 'Bundle fewer source folders, or skip generated sources with ignore globs in posthog.json.'
const MAPPING_HINT =
    'Pass the mapping that ProGuard or R8 writes with -printmapping, such as build/proguard/mapping.txt.'

function tooLarge(subject: string, size: number): HogError {
    return new HogError(
        'jvm_bundle_too_large',
        `${subject} ${Math.ceil(size / BYTES_PER_MB)} MB, more than the ${MAX_FILE_SIZE / BYTES_PER_MB} MB PostHog accepts.`,
        SMALLER_BUNDLE_HINT
    )
}

function isSkippedFolder(parent: string, name: string): boolean {
    if (name.startsWith('.') || name === 'node_modules') {
        return true
    }
    if (BUILD_OUTPUT_FOLDERS.has(name)) {
        return MODULE_MARKERS.some((marker) => existsSync(join(parent, marker)))
    }
    return basename(parent) === 'src' && isTestSourceSet(name)
}

export function listSources(roots: readonly Root[], cwd: string): string[] {
    const files: string[] = []
    for (const root of roots) {
        const folder = resolve(cwd, root.path)
        if (!statSync(folder, { throwIfNoEntry: false })?.isDirectory()) {
            throw new HogError('source_folder_not_found', `${root.path} isn't a folder.`, SOURCE_FOLDERS_HINT)
        }
        // The root itself is always read, also when it is inside a build output folder.
        const found = { files: [] as string[], bundles: [] as string[] }
        walk(folder, found, isSkippedFolder)
        const isSource = (file: string): boolean => SOURCE_EXTENSIONS.some((extension) => file.endsWith(extension))
        files.push(...found.files.filter((file) => isSource(file) && !isIgnored(root, folder, file)))
    }
    return [...new Set(files)]
}

export interface JvmBundleReport {
    id: string
    contentHash: string
    size: number
    file: string | null
    fileCount: number
    skipped: Skip[]
    warnings: string[]
}

export async function bundleSources(
    ctx: Context,
    roots: readonly Root[],
    cwd: string,
    output: string | null,
    mapping: string | null = null
): Promise<JvmBundleReport> {
    const shown = (path: string): string => relative(cwd, path) || path
    if (mapping !== null && !statSync(mapping, { throwIfNoEntry: false })?.isFile()) {
        throw new HogError('proguard_mapping_not_found', `${shown(mapping)} isn't a file.`, MAPPING_HINT)
    }
    const sources = roots.map((root) => root.path)
    const files = listSources(roots, cwd)
    if (files.length === 0) {
        throw new HogError(
            'no_jvm_sources',
            `hog found no Java or Kotlin source files in ${sources.join(', ')}.`,
            SOURCE_FOLDERS_HINT
        )
    }

    const answer = await commandWorker(ctx).jvmBundle(files, mapping, output)
    if (mapping !== null && answer.invalidMapping === 'too_large') {
        throw new HogError(
            'proguard_mapping_too_large',
            `${shown(mapping)} is larger than the ${answer.maxMappingBytes / BYTES_PER_MB} MB PostHog reads from a ProGuard mapping.`,
            MAPPING_HINT
        )
    }
    if (mapping !== null && answer.invalidMapping !== null) {
        throw new HogError(
            'invalid_proguard_mapping',
            answer.invalidMapping === 'not_utf8'
                ? `${shown(mapping)} isn't valid UTF-8, so it can't be a ProGuard mapping.`
                : `${shown(mapping)} is not a valid ProGuard mapping file.`,
            MAPPING_HINT
        )
    }
    const skipped = answer.skipped.map((skip) => ({ path: shown(skip.path), reason: skip.reason }))
    const warnings = answer.conflicts.map(
        ({ key, paths }) =>
            `Left out ${key}: ${paths.map(shown).join(' and ')} have the same package and file name, so PostHog can't tell which one a stack frame points at.`
    )
    const bundle = answer.bundle
    if (bundle === null) {
        if (answer.fileCount > answer.maxFiles) {
            throw new HogError(
                'too_many_jvm_sources',
                `hog found ${answer.fileCount} source files, more than the ${answer.maxFiles} PostHog accepts in one bundle.`,
                SMALLER_BUNDLE_HINT
            )
        }
        if (answer.sourceBytes > answer.maxSourceBytes) {
            throw new HogError(
                'jvm_bundle_too_large',
                `The ${plural(answer.fileCount, 'source file')} hold ${Math.ceil(answer.sourceBytes / BYTES_PER_MB)} MB of code, more than the ${answer.maxSourceBytes / BYTES_PER_MB} MB one bundle can hold.`,
                SMALLER_BUNDLE_HINT
            )
        }
        const details = [
            ...skipped.map((skip) => `\n  ${skip.path}: ${skip.reason}`),
            ...warnings.map((warning) => `\n  ${warning}`),
        ].join('')
        throw new HogError(
            'no_jvm_sources',
            `None of the ${plural(files.length, 'source file')} in ${sources.join(', ')} could be bundled:${details}`,
            SOURCE_FOLDERS_HINT
        )
    }

    if (bundle.size > MAX_FILE_SIZE) {
        if (bundle.path !== null) {
            rmSync(bundle.path, { force: true })
        }
        throw tooLarge(`The ${plural(answer.fileCount, 'source file')} bundle to`, bundle.size)
    }
    return {
        id: bundle.id,
        contentHash: bundle.contentHash,
        size: bundle.size,
        file: bundle.path,
        fileCount: answer.fileCount,
        skipped,
        warnings,
    }
}

// A build that reuses its output folder must not upload the bundle of an earlier build next to the
// new one, so `bundle` keeps only the bundle it just wrote.
export function removeOtherBundles(output: string, kept: string): string[] {
    const removed: string[] = []
    for (const entry of readdirSync(output, { withFileTypes: true })) {
        const path = join(output, entry.name)
        if (entry.isFile() && entry.name.endsWith(JVM_BUNDLE_EXTENSION) && path !== kept) {
            rmSync(path)
            removed.push(path)
        }
    }
    return removed
}

export async function readBundle(
    ctx: Context,
    path: string,
    display: string
): Promise<Exclude<JvmRead, { invalid: string }>> {
    const read = await commandWorker(ctx).jvmRead(path)
    if ('invalid' in read) {
        throw new HogError(
            'invalid_jvm_bundle',
            `${display} isn't a JVM source bundle: ${read.invalid}`,
            'Run `hog error-tracking bundle` again to write a new one.'
        )
    }
    if (read.size > MAX_FILE_SIZE) {
        throw tooLarge(`${display} is`, read.size)
    }
    return read
}

// The first step of `upload` and `process`, before anything can fail the upload, so a build that
// reuses its output folder never packages the ID of an earlier upload.
export function removeMeta(settings: { metaOut?: string | undefined; dryRun: boolean }): void {
    if (settings.metaOut !== undefined && !settings.dryRun) {
        rmSync(join(settings.metaOut, META_PROPERTIES_FILE), { force: true })
    }
}

// Written only after a successful upload: an app that sends an ID PostHog has no sources for gets
// its frames marked as failed to resolve, instead of shown as they are.
export function writeMeta(folder: string, mapId: string, releaseId: string | null): string {
    mkdirSync(folder, { recursive: true })
    const path = join(folder, META_PROPERTIES_FILE)
    const lines = [`${MAP_ID_PROPERTY}=${mapId}`]
    if (releaseId !== null) {
        lines.push(`${RELEASE_ID_PROPERTY}=${releaseId}`)
    }
    writeFileSync(path, `${lines.join('\n')}\n`)
    return path
}
