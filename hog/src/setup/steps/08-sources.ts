import { hostUrl } from '@/posthog/host'

import type { SourceInfo } from '../result'
import { runNext, type SetupRun, type Step } from '../setup-run'
import { loadCatalog } from '../sources/catalog'
import { discoverTools, toWarehouseSources } from '../sources/match'
import { scanFolder } from '../sources/walk'
import { SETUP_COMMAND } from '../state'

// The Wizard sends these events too, with the same names and properties, so the data warehouse sources
// a hog setup finds count with the ones a Wizard run finds.
export const SOURCES_DETECTED_EVENT = 'wizard: warehouse sources detected'
export const CATALOG_UNAVAILABLE_EVENT = 'wizard: tool catalog unavailable'

// Undefined when the catalog couldn't load, which differs from a folder that uses no source.
async function detectSources(run: SetupRun): Promise<SourceInfo[] | undefined> {
    const { runtime, telemetry } = run.ctx
    const { host, projectId } = await run.target()
    const catalog = await loadCatalog(runtime, host)
    if (!catalog.ok) {
        telemetry.capture(CATALOG_UNAVAILABLE_EVENT, { failures: catalog.failures })
        run.context.warnings.push(
            `Couldn't load PostHog's list of tools to look for, so setup didn't look for data you can import: ${Object.values(catalog.failures).join(', ')}`
        )
        return undefined
    }

    const scriptHosts = [...new Set(catalog.detectors.flatMap((detector) => detector.scriptHosts))]
    const scan = await scanFolder(runtime, run.scope.folder, scriptHosts)
    const found = toWarehouseSources(discoverTools(scan, catalog.detectors), catalog.detectors)

    // Every scan sends the event, also one that finds nothing, so the share of projects with a source
    // can be counted.
    telemetry.capture(SOURCES_DETECTED_EVENT, {
        warehouse_source_count: found.length,
        warehouse_source_kinds: found.map((source) => source.kind),
        warehouse_source_modes: found.map((source) => source.mode),
    })
    if (found.length > 0) {
        telemetry.describeRun({
            warehouse_source_kinds: found.map((source) => source.kind).join(','),
            warehouse_source_count: found.length,
        })
    }

    return found.map((source) => ({
        kind: source.kind,
        label: source.label,
        mode: source.mode,
        signal: source.matchedSignal,
        url: hostUrl(
            host,
            `/project/${projectId ?? ''}/data-warehouse/new-source?kind=${encodeURIComponent(source.kind)}`
        ).toString(),
    }))
}

// It only reads, so it never stops on `hog setup`.
export const sources: Step = {
    summary: (run) => {
        const count = run.context.sources?.length
        return count
            ? `Found data PostHog can import from ${count === 1 ? 'one tool' : `${count} tools`}`
            : 'Looked for data PostHog can import'
    },

    async advance(run) {
        if (!run.input.next) {
            return runNext('setup_sources_pending', `Run \`${SETUP_COMMAND}\` to finish setup.`)
        }

        run.context.sources = await detectSources(run)
        await run.complete('sources')
        return undefined
    },
}
