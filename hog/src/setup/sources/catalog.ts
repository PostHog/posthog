import { z } from 'zod'

import { parseJsonOrUndefined } from '@/core/json'
import type { Runtime } from '@/core/runtime'
import { hostUrl, REGION_IDS, REGIONS, regionOf, type Host } from '@/posthog/host'

// The Wizard reads the same catalog from the same public endpoint, so both detect the same tools.
const CATALOG_PATH = '/api/wizard/tool_catalog/'

// Per host. Setup waits on the download, so a host that hangs must not hold it up.
const CATALOG_TIMEOUT_MS = 5_000

const SOURCE_MODES = ['in-cli', 'deep-link'] as const

// `in-cli`: an agent can create the source with `external-data-sources-create` once it has the
// credentials. `deep-link`: the source needs PostHog's new-source page, such as for an OAuth login.
export type SourceMode = (typeof SOURCE_MODES)[number]

// The same contracts PostHog enforces when it builds the catalog. A value that breaks one drops only
// its tool.
const Kind = z.string().regex(/^[A-Za-z0-9]{1,64}$/)
const Label = z.string().regex(/^[\w .,&()+/'!-]{1,80}$/)
const PackageName = z.string().regex(/^[A-Za-z0-9@/._:+~-]{1,214}$/)
const ScriptHost = z.string().regex(/^[a-z0-9.-]{1,253}$/)
// A `^`, then literal characters or groups of literal alternatives, each optionally followed by `?`,
// and an optional `$`.
const EnvKeyPattern = z.string().regex(/^\^(?:(?:[A-Za-z0-9_]|\((?:[A-Za-z0-9_]+\|)*[A-Za-z0-9_]+\))\??)+\$?$/)

// A regex engine backtracks on a pattern such as `^(A|AA)(A|AA)...B$`, so a catalog entry could stall
// the scan. This matcher keeps every key position the pattern can reach, which takes linear time.
export function envKeyMatcher(pattern: string): (key: string) => boolean {
    const toEnd = pattern.endsWith('$')
    const parts = [...pattern.slice(1, toEnd ? -1 : undefined).matchAll(/(?:([A-Za-z0-9_])|\(([^)]+)\))(\?)?/g)].map(
        ([, char, group = '', optional]) => ({ alternatives: char ? [char] : group.split('|'), optional: !!optional })
    )
    return (key) => {
        let positions = new Set([0])
        for (const part of parts) {
            const next = new Set(part.optional ? positions : [])
            for (const position of positions) {
                for (const alternative of part.alternatives) {
                    if (key.startsWith(alternative, position)) {
                        next.add(position + alternative.length)
                    }
                }
            }
            if (next.size === 0) {
                return false
            }
            positions = next
        }
        return !toEnd || positions.has(key.length)
    }
}

const CatalogTool = z.object({
    kind: Kind,
    label: Label,
    warehouse_source_type: Kind.nullable(),
    wizard_setup_mode: z.enum(SOURCE_MODES).nullable(),
    superseded_by: z.array(Kind),
    signals: z.object({
        env_key_patterns: z.array(EnvKeyPattern),
        script_hosts: z.array(ScriptHost),
        packages: z.record(z.string(), z.array(PackageName)),
    }),
})

// Another schema_version can change what a field means, so hog reads none of it.
const CatalogEnvelope = z.object({ schema_version: z.literal(1), tools: z.array(z.unknown()) })

export interface Detector {
    kind: string
    label: string
    warehouseSourceType: string | null
    mode: SourceMode | null
    // Kinds that reach the same data through a more specific source. When one of them matches too,
    // this one drops out, so a Postgres database that Supabase hosts isn't imported twice.
    supersededBy: readonly string[]
    envKeys: readonly ((key: string) => boolean)[]
    scriptHosts: readonly string[]
    packages: Readonly<Record<string, readonly string[]>>
}

export function toDetectors(body: unknown): Detector[] {
    const catalog = CatalogEnvelope.safeParse(body)
    if (!catalog.success) {
        throw new Error('not a version 1 tool catalog')
    }
    return catalog.data.tools.flatMap((entry) => {
        const parsed = CatalogTool.safeParse(entry)
        if (!parsed.success) {
            return []
        }
        const tool = parsed.data
        return [
            {
                kind: tool.kind,
                label: tool.label,
                warehouseSourceType: tool.warehouse_source_type,
                mode: tool.wizard_setup_mode,
                supersededBy: tool.superseded_by,
                envKeys: tool.signals.env_key_patterns.map(envKeyMatcher),
                scriptHosts: tool.signals.script_hosts,
                packages: tool.signals.packages,
            },
        ]
    })
}

type CatalogLoad = { ok: true; detectors: Detector[] } | { ok: false; failures: Record<string, string> }

// US and EU serve the same catalog, so a Cloud host can read it from either. A self-hosted host reads
// only its own, so setup for a self-hosted PostHog sends nothing to PostHog Cloud.
function catalogHosts(host: Host): { name: string; host: Host }[] {
    return regionOf(host)
        ? REGION_IDS.map((id) => ({ name: id as string, host: REGIONS[id] }))
        : [{ name: 'pinned', host }]
}

async function fetchDetectors(runtime: Runtime, host: Host): Promise<Detector[]> {
    const response = await runtime.fetch(hostUrl(host, CATALOG_PATH), {
        timeoutMs: CATALOG_TIMEOUT_MS,
        skipRateLimit: true,
    })
    if (!response.ok) {
        throw new Error(`HTTP ${response.status}`)
    }
    return toDetectors(parseJsonOrUndefined(await response.text(), z.unknown()))
}

// Bun's fetch message can hold request details, so the reason comes from the error's name or code,
// which the warning and the telemetry event both carry.
function failureReason(error: unknown): string {
    if (!(error instanceof Error)) {
        return 'request failed'
    }
    if (error.name === 'TimeoutError') {
        return 'timed out'
    }
    const code = (error as Error & { code?: unknown }).code
    if (typeof code === 'string' && /^[A-Z][A-Za-z0-9_]*$/.test(code)) {
        return code
    }
    return /^HTTP \d{3}$/.test(error.message) ? error.message : 'request failed'
}

export async function loadCatalog(runtime: Runtime, host: Host): Promise<CatalogLoad> {
    const failures: Record<string, string> = {}
    for (const source of catalogHosts(host)) {
        try {
            return { ok: true, detectors: await fetchDetectors(runtime, source.host) }
        } catch (error) {
            failures[source.name] = failureReason(error)
        }
    }
    return { ok: false, failures }
}
