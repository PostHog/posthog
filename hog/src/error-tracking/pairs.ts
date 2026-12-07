import { realpathSync } from 'node:fs'
import { relative, resolve } from 'node:path'

import type { Context } from '@/core/context'
import { HogError } from '@/core/errors'
import { canonical } from '@/core/paths'

import { isHermesBundlePath, isIgnored, isMapOnly, type Artifact } from './discover'
import type { Release } from './release'
import {
    DRY_RUN_RELEASE_WARNING,
    MISSING_RELEASE_WARNING,
    releaseFields,
    releaseRequested,
    resolveJsRelease,
    Session,
    type ErrorTrackingOptions,
    type InjectedReport,
    type ReleaseMode,
    type ReleaseReport,
    type Selection,
    type Skip,
} from './session'
import type { SymbolSetFile } from './upload'
import { commandWorker, type InjectOutcome, type PairState, type Worker } from './worker'

export const isBundle = (artifact: Artifact): boolean =>
    (artifact.kind === 'js' && !isMapOnly(artifact)) ||
    (artifact.kind === 'hermes' && isHermesBundlePath(artifact.path))

export interface OwnedPair {
    pair: PairState
    artifact: Artifact
}

export async function readPairs(
    ctx: Context,
    selection: Selection,
    options: ErrorTrackingOptions,
    skipped: Skip[]
): Promise<OwnedPair[]> {
    const worker = commandWorker(ctx)
    const bundles = selection.artifacts.filter(isBundle)
    // A bundle can name any file as its map, and hog rewrites, uploads and may delete that map, so the
    // worker leaves alone a map outside the selected paths.
    const answers = await worker.readPairs(
        bundles.map((artifact) => artifact.path),
        options.publicPathPrefix,
        selection.roots.map((root) => resolve(selection.cwd, root.path))
    )

    const seen = new Set<string>()
    const pairs: OwnedPair[] = []
    const unused: number[] = []
    for (const [index, artifact] of bundles.entries()) {
        const answer = answers[index]
        if (!answer) {
            continue
        }
        if ('skipped' in answer) {
            skipped.push({ path: artifact.path, reason: answer.skipped })
            continue
        }
        if ('outside' in answer) {
            skipped.push({ path: artifact.display, reason: 'its sourcemap is outside the selected paths' })
            continue
        }

        if (isIgnored(artifact.root, realpathSync(resolve(selection.cwd, artifact.root.path)), answer.mapRealPath)) {
            skipped.push({
                path: artifact.display,
                reason: `its sourcemap matches an ignore pattern in posthog.json`,
                intended: true,
            })
            unused.push(answer.id)
            continue
        }

        if (seen.has(answer.sourcePath)) {
            unused.push(answer.id)
            continue
        }
        seen.add(answer.sourcePath)
        pairs.push({ pair: answer, artifact })
    }

    // The worker holds every pair it read, so the ones hog won't touch are let go.
    await worker.drop(unused)
    return pairs
}

export async function readMapOnly(
    ctx: Context,
    selection: Selection,
    paired: OwnedPair[],
    skipped: Skip[]
): Promise<OwnedPair[]> {
    const referenced = new Set(paired.map(({ pair }) => pair.mapRealPath))
    const maps = selection.artifacts.filter(
        (artifact) => isMapOnly(artifact) && !referenced.has(canonical(artifact.path))
    )
    const answers = await commandWorker(ctx).readMapOnly(
        maps.map((artifact) => artifact.path),
        selection.roots.map((root) => resolve(selection.cwd, root.path))
    )

    const pairs: OwnedPair[] = []
    for (const [index, artifact] of maps.entries()) {
        const answer = answers[index]
        if (!answer) {
            continue
        }
        if ('outside' in answer) {
            skipped.push({ path: artifact.display, reason: 'it resolves outside the selected paths' })
            continue
        }
        if ('skipped' in answer) {
            skipped.push({ path: artifact.display, reason: answer.skipped })
            continue
        }
        pairs.push({ pair: answer, artifact })
    }
    return pairs
}

export interface InjectedPairs {
    release: ReleaseReport | null
    injected: InjectedReport[]
    skipped: Skip[]
    warnings: string[]
    pairs: OwnedPair[]
}

export async function injectPairs(
    ctx: Context,
    selection: Selection,
    options: ErrorTrackingOptions,
    session: Session = new Session(ctx),
    preset?: Release,
    warnMissingRelease = true
): Promise<InjectedPairs> {
    const worker = commandWorker(ctx)
    const skipped: Skip[] = [...selection.skipped]
    const warnings: string[] = []
    const pairs = await readPairs(ctx, selection, options, skipped)
    if (pairs.length === 0) {
        throw new HogError(
            'no_bundles',
            'hog found no JavaScript or Hermes bundles with sourcemaps to inject in those paths.',
            'Check the paths, or pass --public-path-prefix if your sourceMappingURL comments are absolute URLs.'
        )
    }

    // Hermes bundles never carry a release in event mode: the app's own metadata names it.
    const hermes = pairs.filter(({ artifact }) => artifact.kind === 'hermes')
    const js = pairs.filter(({ artifact }) => artifact.kind !== 'hermes')
    const fields = await releaseFields(ctx, options)
    let release = preset
    let reported: ReleaseReport | null = release
        ? { name: release.project, version: release.version, id: release.id }
        : null
    if (!release) {
        const needed =
            options.releaseMode === 'event'
                ? js.length > 0
                : releaseRequested(fields) || pairs.some(({ pair }) => pair.mapReleaseId === null)
        const resolved = needed ? resolveJsRelease(fields, ctx.runtime, selection.cwd, warnings) : undefined
        if (resolved) {
            reported = { name: resolved.name, version: resolved.version, id: null }
            if (options.dryRun) {
                warnings.push(DRY_RUN_RELEASE_WARNING)
            } else {
                release = await session.releases.get(resolved.name, resolved.version, resolved.git)
                reported.id = release.id
            }
        } else if (options.releaseMode === 'event' && js.length > 0) {
            warnings.push(
                'No release could be resolved, so hog injected chunk IDs only and events will carry no release.'
            )
        }
    }
    const releaseId = release?.id ?? null

    const ids = (owned: OwnedPair[]): number[] => owned.map(({ pair }) => pair.id)
    let outcomes: InjectOutcome[]
    if (options.releaseMode === 'event') {
        outcomes = [
            ...(await worker.inject(ids(js), 'event', releaseId, ctx.runtime.now())),
            ...(await worker.inject(ids(hermes), 'event', null, ctx.runtime.now())),
        ]
    } else {
        outcomes = await worker.inject(ids(pairs), 'symbol-set', releaseId, ctx.runtime.now())
    }
    const byId = new Map(outcomes.map((outcome) => [outcome.pair.id, outcome]))
    for (const outcome of outcomes) {
        warnings.push(...outcome.warnings)
    }
    const injected = pairs.map(({ pair, artifact }) => ({ pair: byId.get(pair.id)!.pair, artifact }))

    if (
        warnMissingRelease &&
        options.releaseMode === 'symbol-set' &&
        reported === null &&
        injected.some(({ pair }) => pair.mapReleaseId === null)
    ) {
        warnings.push(MISSING_RELEASE_WARNING)
    }
    if (!options.dryRun) {
        await worker.save(ids(injected))
    }

    const cwd = realpathSync(selection.cwd)
    return {
        release: reported,
        injected: injected.map(({ pair, artifact }) => {
            const outcome = byId.get(pair.id)!
            return {
                path: artifact.display,
                map: relative(cwd, pair.mapPath),
                chunkId: outcome.chunkId,
                action: outcome.action,
            }
        }),
        skipped,
        warnings,
        pairs: injected,
    }
}

export interface PreparedPairs {
    uploads: { owned: OwnedPair; upload: SymbolSetFile }[]
    skipped: Skip[]
    duplicates: string[]
}

export async function preparePairs(
    worker: Worker,
    pairs: OwnedPair[],
    mode: ReleaseMode,
    folder: string | null
): Promise<PreparedPairs> {
    const prepared = await worker.prepare(
        pairs.map(({ pair }) => pair.id),
        mode,
        folder
    )

    const owners = new Map(pairs.map((owned) => [owned.pair.id, owned]))
    return {
        uploads: prepared.prepared.map(({ id, path, ...container }) => ({
            owned: owners.get(id)!,
            upload: { ...container, file: path },
        })),
        skipped: prepared.skipped.map(({ id, reason }) => ({ path: owners.get(id)!.pair.sourcePath, reason })),
        duplicates: prepared.duplicates,
    }
}
