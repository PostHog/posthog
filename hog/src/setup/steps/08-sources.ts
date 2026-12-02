import { randomUUID } from 'node:crypto'
import { z } from 'zod'

import { hostUrl, regionOf, type Host } from '@/posthog/host'
import type { ProjectId } from '@/posthog/ids'
import { VERSION } from '@/version'

import { runNext, type SetupRun, type Step } from '../setup-run'
import { loadCatalog } from '../sources/catalog'
import { workspaceFingerprint } from '../sources/fingerprint'
import { discoverTools, toWarehouseSources, type DetectedTool } from '../sources/match'
import { scanFolder, type FolderScan } from '../sources/walk'
import { SETUP_COMMAND } from '../state'

// The Wizard sends these events too, with the same names and properties, so the data warehouse sources
// a hog setup finds count with the ones a Wizard run finds.
const SOURCES_DETECTED_EVENT = 'wizard: warehouse sources detected'
const CATALOG_UNAVAILABLE_EVENT = 'wizard: tool catalog unavailable'

// A monorepo can use dozens of tools, and a wrap-up that long buries the rest of the message.
export const MAX_SOURCE_LINKS = 6

const SCAN_PROGRAM = 'hog-setup'
const SCAN_TIMEOUT_MS = 5000

// The Wizard records its scans the same way, which lets PostHog offer the sources an app uses. Like
// the Wizard, setup records one only while telemetry is on, and a failure, such as a token without
// the scope, leaves setup as it was. True when PostHog has the scan.
async function recordScan(
    run: SetupRun,
    projectId: ProjectId,
    scan: FolderScan,
    tools: DetectedTool[]
): Promise<boolean> {
    const { runtime, telemetry } = run.ctx
    if (!telemetry.isEnabled) {
        return false
    }
    const body = {
        // The endpoint keeps one scan per session, and each setup run is its own scan.
        session_id: randomUUID(),
        program: SCAN_PROGRAM,
        wizard_version: VERSION,
        workspace_fingerprint: await workspaceFingerprint(runtime, projectId, run.scope.folder),
        scanned_at: new Date(runtime.now()).toISOString(),
        complete: scan.complete,
        tools: tools.map((tool) => ({ kind: tool.kind, signals: tool.signals })),
    }
    return run
        .api()
        .then((api) =>
            api.post(`/api/projects/${projectId}/wizard/discovery/`, body, z.unknown(), { timeoutMs: SCAN_TIMEOUT_MS })
        )
        .then(
            () => true,
            () => false
        )
}

const ConnectLinkSchema = z.object({ connect_url: z.string(), index_url: z.string() })

// The project's connect page lists every source a recorded scan found, and each source has its own page
// under it, where the person signs in or enters credentials and PostHog creates the source. PostHog
// builds these links, so they follow its routes. Without them, as on an older self-hosted PostHog,
// setup links the new-source page. Setup prints the links to a person and an agent, so a link to
// another site than the host counts as none.
async function connectLinks(
    run: SetupRun,
    host: Host,
    projectId: ProjectId,
    sourceTypes: string[]
): Promise<{ index: string; bySource: Map<string, string> } | undefined> {
    const links = await run
        .api()
        .then((api) =>
            Promise.all(
                sourceTypes.map((sourceType) =>
                    api.get(
                        `/api/projects/${projectId}/external_data_sources/connect_link/?source_type=${encodeURIComponent(sourceType)}&return_to=index`,
                        ConnectLinkSchema,
                        { timeoutMs: SCAN_TIMEOUT_MS }
                    )
                )
            )
        )
        .catch(() => undefined)
    const origin = hostUrl(host, '/').origin
    const onHost = (url: string): boolean => URL.canParse(url) && new URL(url).origin === origin
    if (!links?.[0] || !links.every((link) => onHost(link.connect_url) && onHost(link.index_url))) {
        return undefined
    }
    return {
        index: links[0].index_url,
        bySource: new Map(links.map((link, i) => [sourceTypes[i] ?? '', link.connect_url])),
    }
}

// Sets `sources` to undefined when the catalog couldn't load, which differs from a folder that uses no source.
async function detectSources(run: SetupRun): Promise<void> {
    const { runtime, telemetry } = run.ctx
    const { host, projectId } = await run.target()
    const catalog = await loadCatalog(runtime, host)
    // An older self-hosted PostHog serves no catalog, which is not a fault to report.
    if (!catalog.ok && regionOf(host) === undefined) {
        return
    }
    if (!catalog.ok) {
        telemetry.capture(CATALOG_UNAVAILABLE_EVENT, { failures: catalog.failures })
        run.context.warnings.push(
            `Couldn't load PostHog's list of tools to look for, so setup didn't look for data you can import: ${Object.values(catalog.failures).join(', ')}`
        )
        return
    }

    const scriptHosts = [...new Set(catalog.detectors.flatMap((detector) => detector.scriptHosts))]
    const scan = await scanFolder(runtime, run.scope.folder, scriptHosts)
    const tools = discoverTools(scan, catalog.detectors)
    const found = toWarehouseSources(tools, catalog.detectors)

    // Every scan sends the event, also one that finds nothing, so the share of projects with a source
    // can be counted.
    const kinds = found.map((source) => source.kind)
    telemetry.capture(SOURCES_DETECTED_EVENT, {
        warehouse_source_count: found.length,
        warehouse_source_kinds: kinds,
        warehouse_source_modes: found.map((source) => source.mode),
    })
    if (found.length > 0) {
        telemetry.describeRun({
            warehouse_source_kinds: kinds.join(','),
            warehouse_source_count: found.length,
        })
    }
    // Without a recorded scan the connect page lists nothing, and asking for links would send the kinds
    // setup found to PostHog while telemetry is off.
    const recorded = projectId !== undefined && (await recordScan(run, projectId, scan, tools))
    const links =
        recorded && found.length > 0
            ? await connectLinks(run, host, projectId, kinds.slice(0, MAX_SOURCE_LINKS))
            : undefined
    run.context.sourcesIndexUrl = links?.index
    run.context.sources = found.map((source) => ({
        kind: source.kind,
        label: source.label,
        mode: source.mode,
        signal: source.matchedSignal,
        url:
            links?.bySource.get(source.kind) ??
            links?.index ??
            hostUrl(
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

        await detectSources(run)
        await run.complete('sources')
        return undefined
    },
}
