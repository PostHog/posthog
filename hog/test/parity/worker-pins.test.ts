import { describe, expect, test } from 'bun:test'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

const REPOSITORY = join(import.meta.dir, '..', '..', '..')
const EXACT = '='

// posthog-cli is frozen and never gains JVM bundles, so hog-worker pins a newer posthog-symbol-data
// than posthog-cli resolves. The container goldens in hog/worker/src/parity.rs still hold the other
// symbol set types to posthog-cli's bytes.
const NEWER_THAN_POSTHOG_CLI = new Set(['posthog-symbol-data'])

interface Manifest {
    dependencies: Record<string, string | { version?: string }>
}

interface Lockfile {
    package: { name: string; version: string }[]
}

const readToml = <T>(path: string): T => Bun.TOML.parse(readFileSync(join(REPOSITORY, path), 'utf8')) as T

// hog-worker copies posthog-cli's byte-deciding code, so the crates that code calls must resolve to
// the versions posthog-cli builds with. A bump on one side fails here until the other follows.
describe('hog-worker pins the crates posthog-cli resolves', () => {
    const manifest = readToml<Manifest>('hog/worker/Cargo.toml')
    const lockfile = readToml<Lockfile>('cli/Cargo.lock')
    const pinned = Object.entries(manifest.dependencies).flatMap(([name, spec]) => {
        const version = typeof spec === 'string' ? spec : spec.version
        return version?.startsWith(EXACT) ? [[name, version.slice(EXACT.length)] as const] : []
    })

    const resolvedByPosthogCli = (name: string): string[] =>
        lockfile.package.filter((entry) => entry.name === name).map((entry) => entry.version)

    test('some crates are pinned', () => {
        expect(pinned.length).toBeGreaterThan(0)
    })

    test.each(pinned.filter(([name]) => !NEWER_THAN_POSTHOG_CLI.has(name)))('%s %s', (name, version) => {
        expect(resolvedByPosthogCli(name)).toContain(version)
    })

    test.each(pinned.filter(([name]) => NEWER_THAN_POSTHOG_CLI.has(name)))(
        '%s %s is not older than posthog-cli',
        (name, version) => {
            const resolved = resolvedByPosthogCli(name)

            expect(resolved.length).toBeGreaterThan(0)
            expect(resolved.every((cliVersion) => Bun.semver.order(version, cliVersion) >= 0)).toBe(true)
        }
    )
})
