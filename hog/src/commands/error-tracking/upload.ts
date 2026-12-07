import { defineCommand } from '@/core/command'
import { EXIT_USAGE, HogError } from '@/core/errors'
import { removeMeta } from '@/error-tracking/jvm'
import { jvmSourceRoots, select, upload } from '@/error-tracking/run'

import {
    DRY_RUN_OPTION,
    PATHS_OR_STDIN,
    readOptions,
    RELEASE_OPTIONS,
    renderUpload,
    SELECTION_OPTIONS,
    UPLOAD_OPTIONS,
    UPLOAD_SCOPES,
} from './shared'

export default defineCommand({
    description: 'Upload symbols so PostHog can show readable stack traces',
    args: PATHS_OR_STDIN,
    options: { ...SELECTION_OPTIONS, ...UPLOAD_OPTIONS, ...RELEASE_OPTIONS, ...DRY_RUN_OPTION },
    scopes: UPLOAD_SCOPES,
    notes: [
        "hog finds the artifacts in each path and detects their type from the files. A file it can't place, or one that two types could claim, is an error that names --kind. A JavaScript bundle without a sourcemap is skipped.",
        'Supported: JavaScript bundles with sourcemaps, the sourcemap `bun build --compile` writes next to an executable, maps the Hermes compiler composed, ProGuard or R8 mappings (mapping.txt), dSYM bundles, ELF or Mach-O files with debug info, and JVM source bundles.',
        'JavaScript bundles need a chunk ID first: run `hog error-tracking inject`, or use `hog error-tracking process` to do both. A bundle that `bun build` wrote with a sourcemap ends with a `//# debugId=` comment, and uploads under that ID without inject.',
        'Java and Kotlin sources upload as one bundle: run `hog error-tracking bundle` first, or use `hog error-tracking process` with --kind jvm to do both.',
    ].join('\n'),
    examples: [
        'hog error-tracking upload dist',
        'hog error-tracking upload app/build/outputs/mapping/release --map-id "$MAP_ID"',
        'hog et upload build/Build/Products/Release-iphoneos',
        'hog et upload build/posthog --meta-out build/generated/posthog',
        'hog et upload --dry-run',
    ],

    async run({ args, options, ctx }) {
        const settings = await readOptions(options, ctx)
        removeMeta(settings)
        const selection = await select(ctx, args.paths ?? [], settings)
        const sourceRoots = jvmSourceRoots(selection)
        if (sourceRoots.length > 0) {
            throw new HogError(
                'jvm_sources_not_bundled',
                `${sourceRoots[0]!.path} holds JVM source files, and upload sends only the bundle made from them.`,
                'Run `hog error-tracking bundle` on the folder first, or use `hog error-tracking process`, which does both.',
                EXIT_USAGE
            )
        }
        if (selection.artifacts.length === 0) {
            throw new HogError(
                'nothing_to_upload',
                'hog found no artifacts to upload in those paths.',
                'Check the paths, or pass --kind.'
            )
        }
        if (!settings.dryRun) {
            await ctx.ensureScopes(UPLOAD_SCOPES)
        }
        return upload(ctx, selection, settings)
    },

    human({ result, out }) {
        renderUpload(out, result)
    },
})
