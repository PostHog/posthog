import type { Detector, SourceMode } from './catalog'
import type { FolderScan } from './walk'

interface ToolSignal {
    source: string
    // The package name, `.env` key name or script host. Never a `.env` value.
    name: string
    file: string
}

export interface DetectedTool {
    kind: string
    label: string
    warehouseSourceType: string | null
    mode: SourceMode | null
    matchedSignal: string
    signals: ToolSignal[]
}

interface DetectedSource {
    // The warehouse source type, which the new-source page and `external-data-sources-create` take.
    kind: string
    label: string
    mode: SourceMode
    matchedSignal: string
}

const ENV_KEY = 'env_key'
const SCRIPT_HOST = 'script_host'
const MAX_SIGNALS_PER_TOOL = 50

const PACKAGE_LOCATIONS: Readonly<Record<string, string>> = {
    npm: 'package.json',
    pypi: 'Python dependencies',
    rubygems: 'Gemfile',
}

// Both parts come from the repository, so both are code spans: the key matched `[A-Za-z_][A-Za-z0-9_]*`
// and the path went through `reportedPath`, so neither can close its span.
function describeSignal(signal: ToolSignal): string {
    if (signal.source === ENV_KEY) {
        return `found \`${signal.name}\` in \`${signal.file}\``
    }
    if (signal.source === SCRIPT_HOST) {
        return `found a \`${signal.name}\` script in \`${signal.file}\``
    }
    return `found \`${signal.name}\` in ${PACKAGE_LOCATIONS[signal.source] ?? `${signal.source} dependencies`}`
}

function packageFiles(scan: FolderScan): Map<string, Map<string, string[]>> {
    const byEcosystem = new Map<string, Map<string, string[]>>()
    for (const manifest of scan.manifests) {
        const names = byEcosystem.get(manifest.ecosystem) ?? new Map<string, string[]>()
        byEcosystem.set(manifest.ecosystem, names)
        for (const name of manifest.packages) {
            const paths = names.get(name) ?? []
            paths.push(manifest.path)
            names.set(name, paths)
        }
    }
    return byEcosystem
}

// Packages and script hosts come before `.env` keys: they show the code uses the tool, while a key can
// outlive it. A name several files hold counts once, from the first file.
function matchDetector(
    detector: Detector,
    scan: FolderScan,
    packages: Map<string, Map<string, string[]>>
): ToolSignal[] {
    const matched: ToolSignal[] = []
    for (const [ecosystem, names] of Object.entries(detector.packages)) {
        for (const name of names) {
            const file = packages.get(ecosystem)?.get(name)?.[0]
            if (file !== undefined) {
                matched.push({ source: ecosystem, name, file })
            }
        }
    }
    for (const host of detector.scriptHosts) {
        const file = scan.scriptHosts.get(host)?.[0]
        if (file !== undefined) {
            matched.push({ source: SCRIPT_HOST, name: host, file })
        }
    }
    if (detector.envKeys.length > 0) {
        for (const [key, files] of scan.envKeys) {
            const file = files[0]
            if (file !== undefined && detector.envKeys.some((pattern) => pattern.test(key))) {
                matched.push({ source: ENV_KEY, name: key, file })
            }
        }
    }
    return matched.slice(0, MAX_SIGNALS_PER_TOOL)
}

export function discoverTools(scan: FolderScan, detectors: readonly Detector[]): DetectedTool[] {
    const packages = packageFiles(scan)
    return detectors.flatMap((detector) => {
        const signals = matchDetector(detector, scan, packages)
        const [first] = signals
        return first
            ? [
                  {
                      kind: detector.kind,
                      label: detector.label,
                      warehouseSourceType: detector.warehouseSourceType,
                      mode: detector.mode,
                      matchedSignal: describeSignal(first),
                      signals,
                  },
              ]
            : []
    })
}

// The tools PostHog can import, without the ones a more specific match supersedes. A project whose
// Postgres runs on Supabase would otherwise get both, and import the same tables twice.
export function toWarehouseSources(tools: readonly DetectedTool[], detectors: readonly Detector[]): DetectedSource[] {
    const found = new Set(tools.map((tool) => tool.kind))
    const supersededBy = new Map(detectors.map((detector) => [detector.kind, detector.supersededBy]))
    return tools.flatMap(({ kind, label, mode, warehouseSourceType, matchedSignal }) =>
        mode === null ||
        warehouseSourceType === null ||
        (supersededBy.get(kind) ?? []).some((other) => found.has(other))
            ? []
            : [{ kind: warehouseSourceType, label, mode, matchedSignal }]
    )
}
