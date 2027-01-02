import { mkdirSync } from 'node:fs'
import { relative, resolve } from 'node:path'

import { defineCommand } from '@/core/command'
import { EXIT_USAGE, HogError } from '@/core/errors'
import { plural } from '@/core/text'
import { bundleSources, removeOtherBundles } from '@/error-tracking/jvm'
import { selectRoots } from '@/error-tracking/run'

import { DRY_RUN_OPTION, MAPPING_OPTION, warningLines } from './shared'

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
        ...MAPPING_OPTION,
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
        'hog et bundle src/main/java --mapping build/proguard/mapping.txt --output-dir build/posthog',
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

        const { roots, cwd } = await selectRoots(ctx, args.paths ?? [], {}, 'jvm')
        const output = dryRun ? null : resolve(ctx.runtime.cwd(), options.outputDir!)
        if (output !== null) {
            mkdirSync(output, { recursive: true })
        }
        const mapping = options.mapping === undefined ? null : resolve(ctx.runtime.cwd(), options.mapping)
        const bundle = await bundleSources(ctx, roots, cwd, output, mapping)
        const removed = bundle.file === null ? [] : removeOtherBundles(output!, bundle.file)
        const shown = (path: string): string => relative(ctx.runtime.cwd(), path) || path
        return {
            dryRun,
            id: bundle.id,
            mapping: mapping === null ? null : shown(mapping),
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
        const files = `${plural(result.fileCount, 'source file')}${result.mapping === null ? '' : ` and ${result.mapping}`}`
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
