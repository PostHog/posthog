import { mkdirSync } from 'node:fs'
import { relative, resolve } from 'node:path'

import { defineCommand } from '@/core/command'
import { EXIT_USAGE, HogError } from '@/core/errors'
import { plural } from '@/core/text'
import type { Root } from '@/error-tracking/discover'
import { bundleSources, removeOtherBundles } from '@/error-tracking/jvm'
import { checkSourcesInsideProject } from '@/error-tracking/run'

import { DRY_RUN_OPTION, warningLines } from './shared'

const JVM_KIND = 'jvm'

export default defineCommand({
    description: 'Bundle Java and Kotlin source files, so PostHog can show the code around each stack frame',
    args: {
        paths: {
            description: 'Folders of source files, such as src/main/java. Defaults to the jvm sources in posthog.json',
            optional: true,
            variadic: true,
        },
    },
    options: {
        outputDir: {
            type: 'string',
            placeholder: 'folder',
            description: 'The folder to write the bundle to. hog removes any other bundle in it',
        },
        ...DRY_RUN_OPTION,
    },
    scopes: [],
    notes: [
        'hog keys each file by the package it declares, and skips test source sets, build output and hidden folders inside each path.',
        'The bundle ID comes from the files, so the same sources give the same ID in every build and release. It needs no credentials.',
        'Upload the folder with `hog error-tracking upload`, or use `hog error-tracking process` with --kind jvm to bundle and upload in one step.',
    ].join('\n'),
    examples: [
        'hog error-tracking bundle src/main/java src/main/kotlin --output-dir build/posthog',
        'hog et bundle --output-dir build/posthog',
    ],

    async run({ args, options, ctx }) {
        const dryRun = options.dryRun === true
        if (options.outputDir === undefined && !dryRun) {
            throw new HogError(
                'usage_error',
                'Pass --output-dir with the folder to write the bundle to.',
                'For example: --output-dir build/posthog',
                EXIT_USAGE
            )
        }

        let roots: Root[]
        let cwd = ctx.runtime.cwd()
        if (args.paths && args.paths.length > 0) {
            roots = args.paths.map((path) => ({ path, kind: JVM_KIND }))
        } else {
            const loaded = await ctx.config()
            roots = (loaded?.config.errorTracking?.sources ?? []).filter((source) => source.kind === JVM_KIND)
            if (!loaded || roots.length === 0) {
                throw new HogError(
                    'no_paths',
                    'Pass the source folders to bundle, or list them in posthog.json under errorTracking.sources with "kind": "jvm".',
                    'Run `hog config schema` to see the posthog.json format.',
                    EXIT_USAGE
                )
            }
            checkSourcesInsideProject(loaded.root, roots)
            cwd = loaded.root
        }

        const output = dryRun ? null : resolve(ctx.runtime.cwd(), options.outputDir!)
        if (output !== null) {
            mkdirSync(output, { recursive: true })
        }
        const bundle = await bundleSources(ctx, roots, cwd, output)
        const removed = output !== null && bundle.file !== null ? removeOtherBundles(output, bundle.file) : []
        const shown = (path: string): string => relative(ctx.runtime.cwd(), path) || path
        return {
            dryRun,
            id: bundle.id,
            path: bundle.file === null ? null : shown(bundle.file),
            fileCount: bundle.fileCount,
            size: bundle.size,
            contentHash: bundle.contentHash,
            removed: removed.map(shown),
            skipped: bundle.skipped,
            warnings: bundle.warnings,
        }
    },

    human({ result, out }) {
        const files = plural(result.fileCount, 'source file')
        out.report({
            status: result.dryRun ? 'unchanged' : 'done',
            result: result.dryRun
                ? `Dry run: ${files} would be bundled as ${result.id}. No file was written`
                : `Bundled ${files} as ${result.id}`,
            effects: [
                ...(result.path === null ? [] : [`Wrote ${result.path}`]),
                ...result.removed.map((path) => `Removed ${path}`),
            ],
        })
        out.notes({ warnings: warningLines(result) })
    },
})
