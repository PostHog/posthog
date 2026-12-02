import { existsSync, mkdirSync, readdirSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { basename, join, relative, resolve } from 'node:path'

import type { Context } from '@/core/context'
import { HogError } from '@/core/errors'
import { plural } from '@/core/text'

import { isIgnored, JVM_BUNDLE_EXTENSION, type Root } from './discover'
import type { Skip } from './session'
import { MAX_FILE_SIZE } from './upload'
import { commandWorker } from './worker'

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
const TEST_SOURCE_SETS = new Set(['test', 'androidTest', 'testFixtures', 'integrationTest'])

const BYTES_PER_MB = 1024 * 1024

function isSkippedFolder(parent: string, name: string): boolean {
    if (name.startsWith('.') || name === 'node_modules') {
        return true
    }
    if (BUILD_OUTPUT_FOLDERS.has(name)) {
        return MODULE_MARKERS.some((marker) => existsSync(join(parent, marker)))
    }
    return basename(parent) === 'src' && TEST_SOURCE_SETS.has(name)
}

// The root itself is always read, also when it is inside a build output folder.
function walkSources(folder: string, out: string[]): void {
    let entries
    try {
        entries = readdirSync(folder, { withFileTypes: true })
    } catch {
        return
    }
    for (const entry of entries.sort((a, b) => (a.name < b.name ? -1 : 1))) {
        const path = join(folder, entry.name)
        if (entry.isDirectory()) {
            if (!isSkippedFolder(folder, entry.name)) {
                walkSources(path, out)
            }
        } else if (entry.isFile() && SOURCE_EXTENSIONS.some((extension) => entry.name.endsWith(extension))) {
            out.push(path)
        }
    }
}

export function listSources(roots: readonly Root[], cwd: string): string[] {
    const files: string[] = []
    for (const root of roots) {
        const folder = resolve(cwd, root.path)
        if (!statSync(folder, { throwIfNoEntry: false })?.isDirectory()) {
            throw new HogError(
                'source_folder_not_found',
                `${root.path} isn't a folder.`,
                'Pass the folders that hold your .java and .kt files, such as src/main/java.'
            )
        }
        const found: string[] = []
        walkSources(folder, found)
        files.push(...found.filter((file) => !isIgnored(root, folder, file)))
    }
    return [...new Set(files)]
}

export interface JvmBundleReport {
    id: string
    contentHash: string
    size: number
    file: string | null
    fileCount: number
    sources: string[]
    skipped: Skip[]
    warnings: string[]
}

export async function bundleSources(
    ctx: Context,
    roots: readonly Root[],
    cwd: string,
    output: string | null
): Promise<JvmBundleReport> {
    const sources = roots.map((root) => root.path)
    const files = listSources(roots, cwd)
    if (files.length === 0) {
        throw new HogError(
            'no_jvm_sources',
            `hog found no Java or Kotlin source files in ${sources.join(', ')}.`,
            'Pass the folders that hold your .java and .kt files, such as src/main/java.'
        )
    }

    const answer = await commandWorker(ctx).jvmBundle(files, output)
    const shown = (path: string): string => relative(cwd, path) || path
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
                'Bundle fewer source folders, or skip generated sources with ignore globs in posthog.json.'
            )
        }
        const details = [
            ...skipped.map((skip) => `\n  ${skip.path}: ${skip.reason}`),
            ...warnings.map((warning) => `\n  ${warning}`),
        ].join('')
        throw new HogError(
            'no_jvm_sources',
            `None of the ${plural(files.length, 'source file')} in ${sources.join(', ')} could be bundled:${details}`,
            'Pass the folders that hold your .java and .kt files, such as src/main/java.'
        )
    }

    if (bundle.size > MAX_FILE_SIZE) {
        if (bundle.path !== null) {
            rmSync(bundle.path, { force: true })
        }
        throw new HogError(
            'jvm_bundle_too_large',
            `The ${plural(answer.fileCount, 'source file')} bundle to ${Math.ceil(bundle.size / BYTES_PER_MB)} MB, more than the ${MAX_FILE_SIZE / BYTES_PER_MB} MB PostHog accepts.`,
            'Bundle fewer source folders, or skip generated sources with ignore globs in posthog.json.'
        )
    }
    return {
        id: bundle.id,
        contentHash: bundle.contentHash,
        size: bundle.size,
        file: bundle.path,
        fileCount: answer.fileCount,
        sources,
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

export interface ReadJvmBundle {
    id: string
    contentHash: string
    size: number
    fileCount: number
}

export async function readBundle(ctx: Context, path: string, display: string): Promise<ReadJvmBundle> {
    const read = await commandWorker(ctx).jvmRead(path)
    if ('invalid' in read) {
        throw new HogError(
            'invalid_jvm_bundle',
            `${display} isn't a JVM source bundle: ${read.invalid}`,
            'Run `hog error-tracking bundle` again to write a new one.'
        )
    }
    if (read.size > MAX_FILE_SIZE) {
        throw new HogError(
            'jvm_bundle_too_large',
            `${display} is ${Math.ceil(read.size / BYTES_PER_MB)} MB, more than the ${MAX_FILE_SIZE / BYTES_PER_MB} MB PostHog accepts.`,
            'Bundle fewer source folders, or skip generated sources with ignore globs in posthog.json.'
        )
    }
    return read
}

// Runs before any step that can skip or fail the upload, so a build that reuses its output folder
// never packages the ID of an earlier upload.
export function removeMeta(folder: string): void {
    rmSync(join(folder, META_PROPERTIES_FILE), { force: true })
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
