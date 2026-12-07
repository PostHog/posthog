import { afterAll, describe, expect, mock, test } from 'bun:test'
import {
    chmodSync,
    cpSync,
    existsSync,
    mkdirSync,
    mkdtempSync,
    readFileSync,
    rmSync,
    symlinkSync,
    writeFileSync,
} from 'node:fs'
import { tmpdir } from 'node:os'
import { basename, join } from 'node:path'
import { z } from 'zod'

import * as providers from '@/ci/providers/registry'
import { EXIT_FAILURE, EXIT_NEEDS_PERSON, EXIT_SUCCESS, EXIT_USAGE } from '@/core/errors'
import { TelemetryBatch } from '@/core/telemetry'
import { contentHash, SymbolDataType } from '@/error-tracking/container'
import { NO_HERMES_CHUNK_IDS_DRY_RUN_WARNING } from '@/error-tracking/run'
import { deriveBaseName } from '@/error-tracking/symbols'
import { Worker } from '@/error-tracking/worker'
import { FAKE_WORKLOAD_PROVIDER, type HogRun, runHog, TEST_CREDENTIALS } from '@/testing'

import { GIT_REPO, SMALL_MAPPING } from '../../../test/parity/fixtures'
import { HERMES_BUILD } from '../../../test/parity/hermes-fixtures'
import { writeSymbolData, writeZip } from '../../../test/parity/symbol-set-writer'
import { warningLines } from './shared'

function project(files: Record<string, string>): string {
    const folder = mkdtempSync(join(tmpdir(), 'hog-et-'))
    for (const [path, contents] of Object.entries(files)) {
        mkdirSync(join(folder, path, '..'), { recursive: true })
        writeFileSync(join(folder, path), contents)
    }
    return folder
}

mock.module('@/ci/providers/registry', () => ({ ...providers, WORKLOAD_PROVIDERS: [FAKE_WORKLOAD_PROVIDER] }))
afterAll(() => {
    mock.module('@/ci/providers/registry', () => providers)
})

const IN_FAKE_CI = { FAKE_CI: 'true', FAKE_CI_TOKEN: 'eyJoZWFkZXIi.eyJwYXlsb2FkIi.c2lnbmF0dXJl', HOG_PROJECT_ID: '7' }
const WORKLOAD_EXCHANGE = {
    access_token: 'eyJ3b3JrbG9hZCI.eyJ0b2tlbiI.c2lnbmVk',
    token_type: 'Bearer',
    expires_in: 600,
    scope: 'error_tracking:write',
}

const TELEMETRY = 'https://us.i.posthog.com/batch/'

function exception(result: HogRun): unknown {
    return result.requests
        .filter((request) => request.url === TELEMETRY)
        .flatMap((request) => TelemetryBatch.parse(request.body).batch)
        .find((event) => event.event === '$exception')?.properties
}

const UploadOutput = z.looseObject({
    symbolSets: z.array(z.looseObject({ contentHash: z.string() })).default([]),
    skipped: z.array(z.object({ path: z.string(), reason: z.string() })).default([]),
    warnings: z.array(z.string()).default([]),
    release: z.unknown(),
})

const CHUNK_ID = '0b9f3c55-6a1e-4f43-9d9a-3a1f2c7e8b10'
const HERMES_COMPOSED_MAP = JSON.stringify({
    version: 3,
    sources: ['a.ts'],
    names: [],
    mappings: 'AAAA',
    chunk_id: CHUNK_ID,
    x_hermes_function_offsets: { '0': [0] },
})

const EXAMPLE_APP_GIT = {
    branch: 'main',
    commit_id: 'c0ffee00c0ffee00c0ffee00c0ffee00c0ffee00',
    remote_url: 'https://github.com/PostHog/example-app.git',
    repo_name: 'example-app',
}
const OTHER_APP_GIT = {
    branch: 'release',
    commit_id: 'feedface00feedface00feedface00feedface00',
    remote_url: 'https://github.com/PostHog/other-app.git',
    repo_name: 'other-app',
}
const OTHER_APP_REPO: Record<string, string> = {
    '.git/HEAD': `ref: refs/heads/${OTHER_APP_GIT.branch}\n`,
    [`.git/refs/heads/${OTHER_APP_GIT.branch}`]: `${OTHER_APP_GIT.commit_id}\n`,
    '.git/config': `[remote "origin"]\n\turl = ${OTHER_APP_GIT.remote_url}\n`,
}
const CREATED_RELEASE = { id: 'release-1', hash_id: 'hash-1', version: 'version-1', project: 'project-1' }
const ReleaseBody = z.object({ metadata: z.object({ git: z.unknown() }) })

describe('hog error-tracking upload', () => {
    test('release without git or complete coordinates returns null without a request', async () => {
        const result = await runHog(['et', 'release', '--release-version', 'abc123', '-o', 'json'], {
            env: { CLAUDECODE: '1' },
            cwd: project({}),
            useDisk: true,
        })
        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json()).toBeNull()
        expect(result.requests).toEqual([])
    })

    test.each(['inject', 'upload', 'process'] as const)(
        '%s skips an incomplete release without git and warns once',
        async (command) => {
            const folder = project({
                'dist/a.js': 'a();\n//# debugId=11111111-2222-4333-8444-555555555555\n//# sourceMappingURL=a.js.map\n',
                'dist/a.js.map': JSON.stringify({
                    version: 3,
                    sources: ['a.ts'],
                    names: [],
                    mappings: 'AAAA',
                    debugId: '11111111-2222-4333-8444-555555555555',
                }),
            })
            const result = await runHog(
                ['et', command, 'dist', '--release-mode', 'symbol-set', '--release-version', 'abc123', '--dry-run'],
                { env: { CLAUDECODE: '1' }, cwd: folder, useDisk: true }
            )
            expect(result.exitCode).toBe(EXIT_SUCCESS)
            const report = result.json(z.looseObject({ warnings: z.array(z.string()) }))
            expect(
                report.warnings.filter((warning) => warning.includes('Sourcemaps will upload without a release.'))
            ).toHaveLength(1)
            expect(result.requests).toEqual([])
        }
    )

    test.each([
        ['clone', ['packager.map', 'composed.map']],
        ['upload', ['composed.map']],
    ])('%s warns when a Hermes release cannot be resolved', async (command, paths) => {
        const map = {
            version: 3,
            sources: ['a.ts'],
            names: [],
            mappings: 'AAAA',
            chunk_id: '11111111-2222-4333-8444-555555555555',
        }
        const folder = project({
            'packager.map': JSON.stringify(map),
            'composed.map': JSON.stringify({ ...map, x_hermes_function_offsets: { '0': [0] } }),
        })
        const result = await runHog(
            ['et', command, ...paths, '--release-mode', 'symbol-set', '--release-version', 'abc123', '--dry-run'],
            { env: { CLAUDECODE: '1' }, cwd: folder, useDisk: true }
        )
        expect(result.exitCode).toBe(EXIT_SUCCESS)
        const report = result.json(z.looseObject({ warnings: z.array(z.string()) }))
        expect(
            report.warnings.filter((warning) => warning.includes('Sourcemaps will upload without a release.'))
        ).toHaveLength(1)
        expect(result.requests).toEqual([])
    })

    test.each([
        ['the map ID from posthog.json', [], 'map-1'],
        ['--map-id over the one in posthog.json', ['--map-id', 'map-2'], 'map-2'],
    ])('--dry-run plans uploads from posthog.json without credentials, with %s', async (_name, flags, chunkId) => {
        const folder = project({
            'posthog.json': JSON.stringify({
                errorTracking: {
                    release: { name: 'app', version: '2.0' },
                    sources: [{ path: 'build', mapId: 'map-1' }],
                },
            }),
            'build/mapping.txt': SMALL_MAPPING,
            'build/notes.txt': 'not a mapping',
        })
        const result = await runHog(['et', 'upload', '--dry-run', ...flags], {
            env: { CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json()).toEqual({
            dryRun: true,
            release: { name: 'app', version: '2.0', id: null },
            skipped: [],
            warnings: [],
            deletedMaps: [],
            meta: null,
            symbolSets: [
                {
                    path: 'build/mapping.txt',
                    kind: 'proguard',
                    chunkId,
                    contentHash: contentHash(
                        writeSymbolData(SymbolDataType.ProguardMapping, Buffer.from(SMALL_MAPPING))
                    ),
                    size: expect.any(Number),
                    status: 'planned',
                },
            ],
        })
    })

    test.each(['upload', 'process'] as const)(
        '%s - reads the paths from stdin, one per line, and skips a bundle without a sourcemap',
        async (command) => {
            const map = JSON.stringify({ version: 3, sources: ['a.ts'], names: [], mappings: 'AAAA' })
            const folder = project({
                'dist/a.js': 'a();\n//# debugId=11111111-2222-4333-8444-555555555555\n//# sourceMappingURL=a.js.map\n',
                'dist/a.js.map': map,
                'dist/b.js': 'b();\n//# debugId=66666666-7777-4888-8999-aaaaaaaaaaaa\n//# sourceMappingURL=b.js.map\n',
                'dist/b.js.map': map,
                'dist/c.js': 'c();\n//# sourceMappingURL=c.js.map\n',
                'dist/c.js.map': map,
                'dist/no-map.js': 'n();\n',
            })

            const result = await runHog(
                ['et', command, '-', '--kind', 'js', '--release-mode', 'symbol-set', '--dry-run'],
                {
                    env: { CLAUDECODE: '1' },
                    cwd: folder,
                    useDisk: true,
                    stdin: 'dist/a.js\n\n  dist/b.js  \r\ndist/no-map.js\n',
                }
            )

            expect(result.exitCode).toBe(EXIT_SUCCESS)
            const output = result.json(UploadOutput)
            expect(output.symbolSets.map((set) => set.path)).toEqual(['dist/a.js', 'dist/b.js'])
            expect(output.skipped).toEqual([{ path: 'dist/no-map.js', reason: 'hog found no sourcemap for it' }])
        }
    )

    test('upload - fails when stdin has no paths', async () => {
        const result = await runHog(['et', 'upload', '-', '--dry-run'], {
            env: { CLAUDECODE: '1' },
            cwd: project({}),
            useDisk: true,
            stdin: '\n  \n',
        })

        expect(result.exitCode).toBe(EXIT_FAILURE)
        expect(result.error()).toMatchObject({ code: 'empty_paths' })
    })

    test('--dry-run leaves bundles and maps untouched, ignore globs skip files, and unreadable folders are skipped', async () => {
        const bundle = 'a();\n//# sourceMappingURL=a.js.map\n'
        const map = JSON.stringify({ version: 3, sources: ['a.ts'], names: [], mappings: 'AAAA' })
        const folder = project({
            'posthog.json': JSON.stringify({ errorTracking: { sources: [{ path: 'dist', ignore: ['vendor/**'] }] } }),
            'dist/a.js': bundle,
            'dist/a.js.map': map,
            'dist/vendor/b.js': bundle.replace('a.js.map', 'b.js.map'),
            'dist/vendor/b.js.map': map,
            'dist/vendor/cache/c.js': bundle,
        })
        chmodSync(join(folder, 'dist/vendor/cache'), 0o000)

        const result = await runHog(['et', 'process', '--dry-run'], {
            env: { CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json()).toMatchObject({
            dryRun: true,
            injected: [{ path: 'dist/a.js', action: 'injected' }],
            symbolSets: [{ path: 'dist/a.js', kind: 'js', status: 'planned' }],
        })
        expect(readFileSync(join(folder, 'dist/a.js'), 'utf8')).toBe(bundle)
        expect(readFileSync(join(folder, 'dist/a.js.map'), 'utf8')).toBe(map)
    })

    test.each([
        ['HOG_RELEASE_MODE', { HOG_RELEASE_MODE: 'symbol-set' }, {}],
        ['errorTracking.releaseMode in posthog.json', {}, { releaseMode: 'symbol-set' }],
    ])('%s picks symbol-set mode, which mints random chunk IDs', async (_name, env, errorTracking) => {
        const folder = project({
            'posthog.json': JSON.stringify({
                errorTracking: { release: { name: 'app', version: '1' }, ...errorTracking },
            }),
            'dist/a.js': 'a();\n//# sourceMappingURL=a.js.map\n',
            'dist/a.js.map': JSON.stringify({ version: 3, sources: ['a.ts'], names: [], mappings: 'AAAA' }),
        })
        const result = await runHog(['et', 'process', 'dist', '--dry-run'], {
            env: { CLAUDECODE: '1', ...env },
            cwd: folder,
            useDisk: true,
        })
        expect(result.json(UploadOutput).symbolSets).toEqual([
            expect.objectContaining({ chunkId: expect.stringMatching(/^[0-9a-f]{8}-[0-9a-f]{4}-7/) }),
        ])
    })

    const MAP = JSON.stringify({ version: 3, sources: ['a.ts'], names: [], mappings: 'AAAA' })
    const DEBUG_ID = '11111111-2222-4333-8444-555555555555'

    test.each([
        ['invalid UTF-8', Buffer.from([0xff])],
        ['an invalid sourcemap URL', 'b();\n//# sourceMappingURL=%FF.map\n'],
    ] as const)('upload fails when an explicit bundle contains %s', async (_name, source) => {
        const folder = project({
            'a.js': `a();\n//# debugId=${DEBUG_ID}\n//# sourceMappingURL=a.js.map\n`,
            'a.js.map': MAP,
            'b.js.map': MAP,
        })
        writeFileSync(join(folder, 'b.js'), source)

        const result = await runHog(['et', 'upload', '-', '--kind', 'js', '--dry-run'], {
            cwd: folder,
            useDisk: true,
            stdin: 'a.js\nb.js\n',
        })

        expect(result.exitCode).toBe(EXIT_FAILURE)
        expect(result.error()).toMatchObject({ message: expect.stringContaining('b.js') })
    })

    test.each([
        [
            'a reference to a JSON file that is not a sourcemap',
            { 'dist/a.js': 'a();\n//# sourceMappingURL=settings.json\n', 'dist/settings.json': '{"theme":"dark"}' },
            [],
            'dist/settings.json',
            "isn't a sourcemap",
        ],
        [
            'a sourcemap that matches an ignore pattern',
            { 'dist/a.js': 'a();\n//# sourceMappingURL=a.js.map\n', 'dist/a.js.map': MAP },
            ['a.js.map'],
            'dist/a.js.map',
            'ignore pattern',
        ],
        [
            'a sourcemap outside the selected paths',
            { 'dist/a.js': 'a();\n//# sourceMappingURL=../maps/a.js.map\n', 'maps/a.js.map': MAP },
            [],
            'maps/a.js.map',
            'outside the selected paths',
        ],
    ])('inject skips %s and leaves it alone', async (_name, files, ignore, untouched, reason) => {
        const folder = project({
            'posthog.json': JSON.stringify({ errorTracking: { sources: [{ path: 'dist', ignore }] } }),
            'dist/b.js': 'b();\n//# sourceMappingURL=b.js.map\n',
            'dist/b.js.map': MAP,
            ...files,
        })
        const before = readFileSync(join(folder, untouched), 'utf8')
        const result = await runHog(['et', 'inject'], { env: { CLAUDECODE: '1' }, cwd: folder, useDisk: true })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json(UploadOutput).skipped).toEqual([
            { path: expect.stringMatching(/dist\/a\.js$/), reason: expect.stringContaining(reason) },
        ])
        expect(readFileSync(join(folder, untouched), 'utf8')).toBe(before)
    })

    test('process --dry-run keeps a sourcemap in a folder whose name starts with two dots', async () => {
        const folder = project({
            'dist/a.js': 'a();\n//# sourceMappingURL=..maps/a.js.map\n',
            'dist/..maps/a.js.map': MAP,
        })

        const result = await runHog(['et', 'process', 'dist', '--dry-run'], {
            env: { CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
        })

        expect(result.json(UploadOutput).skipped).toEqual([])
        expect(result.json(UploadOutput).symbolSets).toHaveLength(1)
    })

    test('upload --dry-run calls an empty map a bundler problem only when its file is 4096 bytes or more', async () => {
        const files: Record<string, string> = {
            'dist/ok.js': 'a();\n//# sourceMappingURL=ok.js.map\n//# chunkId=00000000-0000-4000-8000-000000000000',
            'dist/ok.js.map': MAP,
        }
        for (const [name, size, id] of [
            ['page', 2900, 1],
            ['stub', 4095, 2],
            ['chunk', 4096, 3],
        ] as const) {
            const tail = `\n//# sourceMappingURL=${name}.js.map\n//# chunkId=00000000-0000-4000-8000-00000000000${id}`
            files[`dist/${name}.js`] = 'a'.repeat(size - tail.length) + tail
            files[`dist/${name}.js.map`] = JSON.stringify({ version: 3, sources: [], names: [], mappings: '' })
        }
        const result = await runHog(['et', 'upload', '--dry-run', 'dist'], {
            env: { CLAUDECODE: '1' },
            cwd: project(files),
            useDisk: true,
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        const reasons = Object.fromEntries(
            result.json(UploadOutput).skipped.map((skip) => [basename(skip.path), skip.reason])
        )
        expect(reasons).toEqual({
            'page.js': 'the sourcemap is empty',
            'stub.js': 'the sourcemap is empty',
            'chunk.js': 'the sourcemap is empty although the file is large. Check your bundler sourcemap setting.',
        })
    })

    test.each([
        ['a path that climbs out with ..', (_folder: string) => '../maps/a.js.map'],
        ['an absolute path', (folder: string) => join(folder, 'maps/a.js.map')],
    ])(
        'upload --delete-after leaves alone a sourcemap outside the selected paths, named by %s',
        async (_name, reference) => {
            const folder = project({ 'maps/a.js.map': MAP })
            const bundle = `a();\n//# debugId=${DEBUG_ID}\n//# sourceMappingURL=${reference(folder)}\n`
            mkdirSync(join(folder, 'dist'))
            writeFileSync(join(folder, 'dist/a.js'), bundle)

            const result = await runHog(['et', 'upload', 'dist', '--delete-after', '--release-version', '1.0'], {
                env: { ...TEST_CREDENTIALS, CLAUDECODE: '1' },
                cwd: folder,
                useDisk: true,
            })

            expect(result.json(UploadOutput).skipped).toEqual([
                { path: 'dist/a.js', reason: 'its sourcemap is outside the selected paths' },
            ])
            expect(readFileSync(join(folder, 'maps/a.js.map'), 'utf8')).toBe(MAP)
            expect(readFileSync(join(folder, 'dist/a.js'), 'utf8')).toBe(bundle)
            expect(result.requests).toEqual([])
        }
    )

    test('--delete-after leaves alone CSS maps outside the selected paths, ignored maps, and JSON that is not a map', async () => {
        const folder = project({
            'posthog.json': JSON.stringify({
                errorTracking: { sources: [{ path: 'dist', ignore: ['ignored.css.map'] }] },
            }),
            'dist/app.js': 'a();\n//# sourceMappingURL=app.js.map\n//# chunkId=chunk-1\n',
            'dist/app.js.map': JSON.stringify({ chunk_id: 'chunk-1', version: 3, sources: ['a.ts'], mappings: 'AAAA' }),
            'dist/broken.css': 'a{}\n/*# sourceMappingURL=%FF.css.map */\n',
            'dist/outside.css': 'a{}\n/*# sourceMappingURL=../maps/outside.css.map */\n',
            'maps/outside.css.map': MAP,
            'dist/settings.css': 'a{}\n/*# sourceMappingURL=settings.json */\n',
            'dist/settings.json': '{"theme":"dark"}',
            'dist/ignored.css': 'a{}\n/*# sourceMappingURL=ignored.css.map */\n',
            'dist/ignored.css.map': MAP,
            'dist/kept.css': 'a{}\n/*# sourceMappingURL=kept.css.map */\n',
            'dist/kept.css.map': MAP,
        })

        const result = await runHog(['et', 'upload', '--delete-after'], {
            env: { ...TEST_CREDENTIALS, CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
            respond: (url) =>
                url.endsWith('/bulk_check_upload')
                    ? { status: 200, body: { chunk_ids_to_upload: [] } }
                    : { status: 404, body: { detail: 'Not found.' } },
        })

        expect(result.json()).toMatchObject({
            deletedMaps: ['dist/app.js.map', 'dist/kept.css.map'],
            warnings: [
                expect.stringContaining("broken.css: its sourcemap reference can't be read"),
                expect.stringContaining('resolves outside the selected paths'),
            ],
        })
        expect(readFileSync(join(folder, 'dist/kept.css'), 'utf8')).toBe('a{}\n')
        for (const path of ['maps/outside.css.map', 'dist/settings.json', 'dist/ignored.css.map']) {
            expect(existsSync(join(folder, path))).toBe(true)
        }
    })

    // Bun 1.4.2 `--compile --minify --sourcemap=external` output. The smallest program hog-worker reads as Bun's
    // stands in for the 60 MB executable.
    const BUN_COMPILED_MAP =
        '{\n  "version": 3,\n  "sources": ["src/lib/helper.ts", "src/index.ts"],\n  "sourcesContent": [\n    "export function checkout(cart: string[]): number {\\n    if (cart.length === 0) {\\n        throw new Error(\'The cart is empty\')\\n    }\\n    return cart.length\\n}\\n",\n    "import { checkout } from \'./lib/helper\'\\n\\ntry {\\n    checkout([])\\n} catch (error) {\\n    console.log((error as Error).stack)\\n}\\n"\n  ],\n  "mappings": ";AAAO,SAAS,CAAQ,CAAC,EAAwB,CAC7C,GAAI,EAAK,SAAW,EAChB,MAAU,MAAM,mBAAmB,EAEvC,OAAO,EAAK,OCFhB,GAAI,CACA,EAAS,CAAC,CAAC,EACb,MAAO,EAAO,CACZ,QAAQ,IAAK,EAAgB,KAAK",\n  "debugId": "0DEC47A8FA89B47E64756E2164756E21",\n  "names": []\n}'
    const BUN_COMPILED_DEBUG_ID = '0DEC47A8FA89B47E64756E2164756E21'

    test.each([
        {
            platform: 'Linux',
            executable: 'compiled/app',
            map: 'compiled/app.map',
            header: compiledBunProgram(),
            skipped: [{ path: 'compiled/app', reason: expect.stringContaining('compiled/app.map') }],
        },
        {
            platform: 'Windows (--outfile app.exe)',
            executable: 'compiled/app.exe',
            map: 'compiled/app.exe.map',
            header: compiledBunWindowsProgram(),
            skipped: [],
        },
        {
            platform: 'Windows (--outfile app)',
            executable: 'compiled/app.exe',
            map: 'compiled/app.map',
            header: compiledBunWindowsProgram(),
            skipped: [],
        },
        {
            platform: 'Windows (--outfile app.v1)',
            executable: 'compiled/app.v1.exe',
            map: 'compiled/app.v1.map',
            header: compiledBunWindowsProgram(),
            skipped: [],
        },
    ])(
        'upload sends only the map next to a $platform Bun executable, under its debug ID, and --delete-after deletes only that map',
        async ({ executable, map, header, skipped }) => {
            // An old bundle's map: `app.js` is not the executable, so it stays skipped beside `app.exe`.
            const staleMap =
                '{"version":3,"sources":["src/old.ts"],"sourcesContent":["export const old = 1"],"names":[],"mappings":"AAAA","debugId":"6C1D3A7F0E2B4C9864756E2164756E21"}'
            const folder = project({ [map]: BUN_COMPILED_MAP, 'compiled/app.js.map': staleMap })
            writeFileSync(join(folder, executable), new Uint8Array(header))

            const result = await runHog(['et', 'upload', 'compiled', '--delete-after'], {
                env: { ...TEST_CREDENTIALS, CLAUDECODE: '1' },
                cwd: folder,
                useDisk: true,
                respond: (url) =>
                    url.endsWith('/bulk_check_upload')
                        ? { status: 200, body: { chunk_ids_to_upload: [] } }
                        : { status: 404, body: { detail: 'Not found.' } },
            })

            expect(result.exitCode).toBe(EXIT_SUCCESS)
            expect(result.json()).toMatchObject({
                symbolSets: [{ path: map, kind: 'js', chunkId: BUN_COMPILED_DEBUG_ID }],
                skipped,
                deletedMaps: [map],
            })
            expect(readFileSync(join(folder, executable))).toEqual(Buffer.from(header))
        }
    )

    // The smallest 64-bit ELF executable that hog-worker reads as a program `bun build --compile` wrote.
    function compiledBunProgram(): Buffer {
        return elfWithBunSection(Buffer.from('module graph\n---- Bun! ----\n'))
    }

    // The smallest PE file hog-worker reads as a program `bun build --compile` wrote for Windows.
    function compiledBunWindowsProgram(): Buffer {
        const SIGNATURE_AT = 0x40
        const COFF_HEADER_SIZE = 20
        const SECTION_HEADER_SIZE = 40
        const bun = Buffer.from('module graph\n---- Bun! ----\n')
        const dosHeader = Buffer.alloc(SIGNATURE_AT)
        dosHeader.write('MZ')
        dosHeader.writeUInt32LE(SIGNATURE_AT, 0x3c) // e_lfanew
        const coffHeader = Buffer.alloc(COFF_HEADER_SIZE)
        coffHeader.writeUInt16LE(0x8664, 0) // Machine: x86-64
        coffHeader.writeUInt16LE(1, 2) // NumberOfSections
        const section = Buffer.alloc(SECTION_HEADER_SIZE)
        section.write('.bun')
        section.writeUInt32LE(bun.length, 8) // VirtualSize
        section.writeUInt32LE(bun.length, 16) // SizeOfRawData
        section.writeUInt32LE(SIGNATURE_AT + 4 + COFF_HEADER_SIZE + SECTION_HEADER_SIZE, 20) // PointerToRawData
        return Buffer.concat([dosHeader, Buffer.from('PE\0\0'), coffHeader, section, bun])
    }

    // The plain Bun runtime has the section too, but empty.
    function ordinaryElfBinary(): Buffer {
        return elfWithBunSection(Buffer.alloc(64))
    }

    function elfWithBunSection(bun: Buffer): Buffer {
        const HEADER_SIZE = 64
        const SHT_PROGBITS = 1
        const SHT_STRTAB = 3
        const names = Buffer.from('\0.bun\0.shstrtab\0')
        const header = Buffer.alloc(HEADER_SIZE)
        header.set([0x7f, 0x45, 0x4c, 0x46, 2, 1, 1]) // ELF magic, 64-bit, little-endian, version 1
        header.writeUInt16LE(2, 16) // e_type: ET_EXEC
        header.writeUInt16LE(0x3e, 18) // e_machine: x86-64
        header.writeUInt32LE(1, 20) // e_version
        header.writeBigUInt64LE(BigInt(HEADER_SIZE + bun.length + names.length), 40) // e_shoff
        header.writeUInt16LE(HEADER_SIZE, 52) // e_ehsize
        header.writeUInt16LE(HEADER_SIZE, 58) // e_shentsize
        header.writeUInt16LE(3, 60) // e_shnum
        header.writeUInt16LE(2, 62) // e_shstrndx
        const section = (name: string, type: number, offset: number, size: number): Buffer => {
            const entry = Buffer.alloc(HEADER_SIZE)
            entry.writeUInt32LE(names.indexOf(name), 0)
            entry.writeUInt32LE(type, 4)
            entry.writeBigUInt64LE(BigInt(offset), 24)
            entry.writeBigUInt64LE(BigInt(size), 32)
            return entry
        }
        return Buffer.concat([
            header,
            bun,
            names,
            section('', 0, 0, 0),
            section('.bun', SHT_PROGBITS, HEADER_SIZE, bun.length),
            section('.shstrtab', SHT_STRTAB, HEADER_SIZE + bun.length, names.length),
        ])
    }

    test.each([
        {
            program: 'a compiled Bun program with no sourcemap beside it',
            binary: compiledBunProgram,
            map: undefined,
            message: 'compiled/app: it is a compiled Bun program with no sourcemap next to it.',
            hint: 'Build with `bun build --compile --sourcemap`, then upload again.',
        },
        {
            // The map beside it does not take the place of its native upload.
            program: 'an ordinary binary with a sourcemap beside it',
            binary: ordinaryElfBinary,
            map: BUN_COMPILED_MAP,
            message: 'compiled/app: it has no debug info.',
            hint: 'Build with debug info and a build ID, and upload before stripping.',
        },
    ])('upload says what $program needs', async ({ binary, map, message, hint }) => {
        const folder = project(map ? { 'compiled/app.map': map } : {})
        mkdirSync(join(folder, 'compiled'), { recursive: true })
        writeFileSync(join(folder, 'compiled/app'), binary())

        const result = await runHog(['et', 'upload', 'compiled', '--dry-run'], {
            env: { CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
        })

        expect(result.exitCode).toBe(EXIT_FAILURE)
        expect(result.error()).toMatchObject({
            code: 'no_debug_symbols',
            message: expect.stringContaining(message),
            hint,
        })
    })

    // `bun build --target=bun --format=cjs --minify --sourcemap=external` output from Bun 1.4.2.
    const BUN_CJS_BUNDLE =
        '// @bun @bun-cjs\n(function(exports, require, module, __filename, __dirname) {function o(r){if(r<=0)throw Error("Quantity must be positive");return r*2}try{o(0)}catch(r){console.log(r.stack?.split(`\n`)[1])}})\n\n//# debugId=F7440A4A8409B52E64756E2164756E21\n'
    const BUN_CJS_MAP =
        '{\n  "version": 3,\n  "sources": ["../src/checkout.ts", "../src/index.ts"],\n  "sourcesContent": [\n    "export function lineTotal(quantity: number): number {\\n    if (quantity <= 0) throw new Error(\'Quantity must be positive\')\\n    return quantity * 2\\n}\\n",\n    "import { lineTotal } from \'./checkout\'\\ntry { lineTotal(0) } catch (e) { console.log((e as Error).stack?.split(\'\\\\n\')[1]) }\\n"\n  ],\n  "mappings": ";4DAAO,SAAS,CAAS,CAAC,EAA0B,CAChD,GAAI,GAAY,EAAG,MAAU,MAAM,2BAA2B,EAC9D,OAAO,EAAW,ECDtB,GAAI,CAAE,EAAU,CAAC,EAAI,MAAO,EAAG,CAAE,QAAQ,IAAK,EAAY,OAAO,MAAM;AAAA,CAAI,EAAE,EAAE",\n  "debugId": "F7440A4A8409B52E64756E2164756E21",\n  "names": []\n}'

    test('process leaves a Bun CommonJS bundle as Bun wrote it, uploads it under its debug ID, and warns about the map left beside it', async () => {
        const folder = project({ 'dist/index.js': BUN_CJS_BUNDLE, 'dist/index.js.map': BUN_CJS_MAP })

        const result = await runHog(['et', 'process', 'dist'], {
            env: { ...TEST_CREDENTIALS, CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
            respond: (url) =>
                url.endsWith('/bulk_check_upload')
                    ? { status: 200, body: { chunk_ids_to_upload: [] } }
                    : { status: 404, body: { detail: 'Not found.' } },
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json()).toMatchObject({
            injected: [{ path: 'dist/index.js', chunkId: 'F7440A4A8409B52E64756E2164756E21', action: 'unchanged' }],
            symbolSets: [{ path: 'dist/index.js', kind: 'js', chunkId: 'F7440A4A8409B52E64756E2164756E21' }],
            warnings: expect.arrayContaining([
                expect.stringContaining('Bun stops running this bundle'),
                expect.stringContaining('Add --delete-after'),
            ]),
        })
        expect(readFileSync(join(folder, 'dist/index.js'), 'utf8')).toBe(BUN_CJS_BUNDLE)
    })

    test('upload escapes control characters in the paths of the maps it deletes', async () => {
        const bundle = 'dist/a\u001b[2J\nb.js'
        const folder = project({ [bundle]: `a();\n//# debugId=${DEBUG_ID}\n`, [`${bundle}.map`]: MAP })

        const result = await runHog(['et', 'upload', 'dist', '--delete-after'], {
            env: { ...TEST_CREDENTIALS, NO_COLOR: '1' },
            stdoutIsTTY: true,
            cwd: folder,
            useDisk: true,
            respond: (url) =>
                url.endsWith('/bulk_check_upload')
                    ? { status: 200, body: { chunk_ids_to_upload: [] } }
                    : { status: 404, body: { detail: 'Not found.' } },
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.stdout).toContain('Deleted dist/a\\x1b[2J\\nb.js.map')
        expect(result.stdout).not.toContain('\u001b')
    })

    test('warning lines escape the terminal control characters a file name can carry', () => {
        expect(
            warningLines({
                skipped: [
                    {
                        path: 'dist/\u001b[2Japp\nDeleted /etc/hosts.js',
                        reason: 'its sourcemap is outside the selected paths',
                    },
                ],
                warnings: ['dist/\u001b]0;title\u0007app.js: Bun stops running this bundle'],
            })
        ).toEqual([
            'Skipped dist/\\x1b[2Japp\\nDeleted /etc/hosts.js: its sourcemap is outside the selected paths',
            'dist/\\x1b]0;title\\x07app.js: Bun stops running this bundle',
        ])
    })

    test.skipIf(process.getuid?.() === 0)('inject changes no bundle when a map cannot be written', async () => {
        const bundle = 'a();\n//# sourceMappingURL=a.js.map\n'
        const folder = project({ 'dist/a.js': bundle, 'dist/a.js.map': MAP })
        chmodSync(join(folder, 'dist/a.js.map'), 0o444)
        const result = await runHog(['et', 'inject', 'dist'], { env: { CLAUDECODE: '1' }, cwd: folder, useDisk: true })

        expect(result.exitCode).toBe(EXIT_FAILURE)
        expect(readFileSync(join(folder, 'dist/a.js'), 'utf8')).toBe(bundle)
    })

    test('a universal binary with a slice that does not parse keeps its other slices', async () => {
        const slice = readFileSync(join(import.meta.dir, '../../../test/parity/native/bin/apple/Shop.dwarf'))
        const header = Buffer.alloc(48)
        header.writeUInt32BE(0xcafebabe, 0)
        header.writeUInt32BE(2, 4)
        const arches: [number, number, number][] = [
            [0x0100000c, 4096, slice.length],
            [0x01000007, 4096 + slice.length, 8],
        ]
        for (const [index, [cputype, offset, size]] of arches.entries()) {
            header.writeUInt32BE(cputype, 8 + index * 20)
            header.writeUInt32BE(offset, 16 + index * 20)
            header.writeUInt32BE(size, 20 + index * 20)
        }
        const folder = project({})
        const path = join(folder, 'Shop')
        writeFileSync(path, Buffer.concat([header, Buffer.alloc(4096 - 48), slice, Buffer.alloc(8)]))

        const worker = new Worker()

        const files = await worker.nativeCandidates([path]).finally(() => worker.close())

        expect(files).toEqual([
            {
                candidates: [
                    expect.objectContaining({ format: 'macho', debugId: expect.any(String) }),
                    { problem: 'unparseable_slice' },
                ],
            },
        ])
    })

    test('--dry-run plans a Hermes map once when two paths overlap', async () => {
        const composed = 'android/hbc/index.android.bundle.hbc.composed.map'
        const folder = project({
            ...HERMES_BUILD,
            [composed]: HERMES_BUILD[composed]!.replace('{', '{"chunk_id":"0b9f3c55-6a1e-4f43-9d9a-3a1f2c7e8b10",'),
        })
        const result = await runHog(['et', 'upload', '--dry-run', 'android', 'android/hbc'], {
            env: { CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
        })
        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json(UploadOutput).symbolSets).toEqual([
            expect.objectContaining({ path: composed, kind: 'hermes' }),
        ])
    })

    test('upload fails when Hermes bundles have no composed maps', async () => {
        const { 'android/hbc/index.android.bundle.hbc.composed.map': _composed, ...metroOnly } = HERMES_BUILD
        const folder = project(metroOnly)
        const result = await runHog(['et', 'upload', '--dry-run', 'android'], {
            env: { CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
        })
        expect(result.exitCode).toBe(EXIT_FAILURE)
        expect(result.error()).toMatchObject({ code: 'no_hermes_maps' })
    })

    test('a dry-run Hermes upload after a dry-run clone passes, and a real upload still needs the chunk ID', async () => {
        const packager = 'android/index.android.bundle.map'
        const composed = 'android/hbc/index.android.bundle.hbc.composed.map'
        const folder = project({
            ...HERMES_BUILD,
            [packager]: HERMES_BUILD[packager]!.replace('{', `{"chunk_id":"${CHUNK_ID}",`),
        })
        const run = (args: string[]): ReturnType<typeof runHog> =>
            runHog(['et', ...args], { env: { ...TEST_CREDENTIALS, CLAUDECODE: '1' }, cwd: folder, useDisk: true })

        const cloned = await run(['clone', packager, composed, '--dry-run'])
        const dryRun = await run(['upload', 'android/hbc', '--kind', 'hermes', '--dry-run'])

        expect(cloned.exitCode).toBe(EXIT_SUCCESS)
        expect(dryRun.exitCode).toBe(EXIT_SUCCESS)
        expect(dryRun.json(UploadOutput)).toMatchObject({
            symbolSets: [],
            skipped: [{ path: composed, reason: expect.stringContaining('no chunk ID') }],
            warnings: expect.arrayContaining([NO_HERMES_CHUNK_IDS_DRY_RUN_WARNING]),
        })
        expect([...cloned.requests, ...dryRun.requests]).toEqual([])
        expect(readFileSync(join(folder, composed), 'utf8')).toBe(HERMES_BUILD[composed]!)

        const real = await run(['upload', 'android/hbc', '--kind', 'hermes'])

        expect(real.exitCode).toBe(EXIT_FAILURE)
        expect(real.error()).toMatchObject({ code: 'no_hermes_chunk_ids' })
    })

    const NATIVE = join(import.meta.dir, '../../../test/parity/native/bin')
    const TRUNCATED_ELF = Buffer.concat([Buffer.from([0x7f]), Buffer.from('ELF and nothing an ELF header holds')])

    test.each([
        [
            'other uploads go ahead when no native file is usable',
            readFileSync(join(NATIVE, 'linux/checkout-no-debug')),
            ['mapping.txt', '--map-id', 'map-1'],
            EXIT_SUCCESS,
            'map-1',
        ],
        [
            'the failure names every skipped native file',
            readFileSync(join(NATIVE, 'linux/checkout-no-debug')),
            [],
            EXIT_FAILURE,
            'bin/native: ',
        ],
        [
            'a file that does not parse is skipped',
            TRUNCATED_ELF,
            [],
            EXIT_FAILURE,
            "bin/native: hog couldn't parse it: ",
        ],
    ])('upload: %s', async (_name, binary, paths, exitCode, expected) => {
        const folder = project({ 'mapping.txt': SMALL_MAPPING })
        mkdirSync(join(folder, 'bin'))
        writeFileSync(join(folder, 'bin/native'), binary)
        const result = await runHog(['et', 'upload', '--dry-run', 'bin', ...paths], {
            env: { CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
        })
        expect(result.exitCode).toBe(exitCode)
        expect(
            exitCode === EXIT_SUCCESS ? JSON.stringify(result.json(UploadOutput).symbolSets) : result.error().message
        ).toContain(expected)
    })

    test.each([
        ['nothing is skipped', false, '• Uploaded 0 symbol sets, 1 already present'],
        ['a native file has no debug info', true, '! Uploaded 0 symbol sets, 1 already present, 1 skipped'],
    ])('upload marks the result partial only when a file is unusable: %s', async (_name, withNative, summary) => {
        const folder = project({ 'mapping.txt': SMALL_MAPPING })
        mkdirSync(join(folder, 'bin'))
        if (withNative) {
            writeFileSync(join(folder, 'bin/native'), readFileSync(join(NATIVE, 'linux/checkout-no-debug')))
        }

        const result = await runHog(['et', 'upload', 'bin', 'mapping.txt', '--map-id', 'map-1'], {
            env: { ...TEST_CREDENTIALS, NO_COLOR: '1' },
            stdoutIsTTY: true,
            cwd: folder,
            useDisk: true,
            respond: (url) =>
                url.endsWith('/bulk_check_upload')
                    ? { status: 200, body: { chunk_ids_to_upload: [] } }
                    : { status: 404, body: { detail: 'Not found.' } },
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.stdout.split('\n')[0]).toBe(summary)
    })

    test.each([
        ['skips a dSYM member that matches an ignore glob', ['Shop.app.dSYM/Contents/Resources/DWARF/**'], false],
        ['follows a dSYM member that is a symlink, as posthog-cli does', [], true],
    ])('upload %s', async (_name, ignore, linkOutside) => {
        const folder = project({
            'posthog.json': JSON.stringify({ errorTracking: { sources: [{ path: 'apple', ignore }] } }),
        })
        cpSync(join(NATIVE, 'apple/Shop.app.dSYM'), join(folder, 'apple/Shop.app.dSYM'), { recursive: true })
        if (linkOutside) {
            const member = join(folder, 'apple/Shop.app.dSYM/Contents/Resources/DWARF/Shop')
            cpSync(member, join(folder, 'outside/Shop'))
            rmSync(member)
            symlinkSync(join(folder, 'outside/Shop'), member)
        }
        const result = await runHog(['et', 'upload', '--dry-run'], {
            env: { CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
        })

        if (linkOutside) {
            expect(result.exitCode).toBe(EXIT_SUCCESS)
            expect(result.json(UploadOutput).symbolSets).toEqual([
                expect.objectContaining({ path: 'apple/Shop.app.dSYM', status: 'planned' }),
            ])
        } else {
            expect(result.exitCode).toBe(EXIT_FAILURE)
            expect(result.error()).toMatchObject({
                code: 'no_debug_symbols',
                message: expect.stringContaining('apple/Shop.app.dSYM: '),
            })
        }
    })

    test('--include-source leaves out sources that match an ignore glob, also through a symlinked root', async () => {
        // The fixture's DWARF names its sources under this folder.
        const sources = '/tmp/hog-parity-native'
        rmSync(sources, { recursive: true, force: true })
        cpSync(join(NATIVE, '../src'), sources, { recursive: true })
        cpSync(join(NATIVE, 'linux/checkout'), join(sources, 'bin/checkout'))
        // posthog.json sources must stay inside the project, so the project is the source folder and
        // the link points back at it. Discovery doesn't follow linked folders, so the link is no loop.
        symlinkSync(sources, join(sources, 'linked'))
        const plan = async (ignore: string[], linked = false): Promise<string> => {
            writeFileSync(
                join(sources, 'posthog.json'),
                JSON.stringify({ errorTracking: { sources: [{ path: linked ? 'linked' : '.', ignore }] } })
            )

            const result = await runHog(['et', 'upload', '--dry-run', '--include-source'], {
                env: { CLAUDECODE: '1' },
                cwd: sources,
                useDisk: true,
            })
            expect(result.exitCode).toBe(EXIT_SUCCESS)
            return result.json(UploadOutput).symbolSets[0]!.contentHash
        }
        try {
            const all = await plan([])
            rmSync(join(sources, 'checkout.c'))
            const withoutCheckout = await plan([])
            cpSync(join(NATIVE, '../src/checkout.c'), join(sources, 'checkout.c'))

            expect(withoutCheckout).not.toBe(all)
            expect(await plan(['checkout.c'])).toBe(withoutCheckout)
            expect(await plan(['checkout.c'], true)).toBe(withoutCheckout)
        } finally {
            rmSync(sources, { recursive: true, force: true })
        }
    })

    test.each([
        ['an absolute path', (outside: string) => outside],
        ['a path that climbs out with ..', (outside: string) => join('..', basename(outside))],
        [
            'a link out of the project',
            (outside: string, folder: string) => {
                symlinkSync(outside, join(folder, 'linked'))
                return 'linked'
            },
        ],
    ])('errorTracking.sources refuses %s, which still works on the command line', async (_name, source) => {
        const outside = project({ 'mapping.txt': SMALL_MAPPING })
        const folder = project({})
        const path = source(outside, folder)
        writeFileSync(
            join(folder, 'posthog.json'),
            JSON.stringify({ errorTracking: { sources: [{ path, mapId: 'map-1' }] } })
        )
        const run = (args: string[]): ReturnType<typeof runHog> =>
            runHog(['et', 'upload', '--dry-run', ...args], { env: { CLAUDECODE: '1' }, cwd: folder, useDisk: true })

        const fromConfig = await run([])
        const fromCommandLine = await run([path, '--map-id', 'map-1'])

        expect(fromConfig.exitCode).toBe(EXIT_FAILURE)
        expect(fromConfig.error()).toMatchObject({ code: 'unsafe_source_path', hint: expect.any(String) })
        expect(fromCommandLine.exitCode).toBe(EXIT_SUCCESS)
        expect(fromCommandLine.json(UploadOutput).symbolSets).toHaveLength(1)
    })

    test('--dry-run reads the release from the repository a symlinked mapping points into', async () => {
        const repository = project({ ...GIT_REPO, 'app/mapping.txt': SMALL_MAPPING })
        const outside = project({})
        symlinkSync(join(repository, 'app/mapping.txt'), join(outside, 'mapping.txt'))
        const result = await runHog(['et', 'upload', '--dry-run', 'mapping.txt', '--map-id', 'map-1'], {
            env: { CLAUDECODE: '1' },
            cwd: outside,
            useDisk: true,
        })
        expect(result.json(UploadOutput).release).toEqual({
            name: 'example-app',
            version: 'c0ffee00c0ffee00c0ffee00c0ffee00c0ffee00',
            id: null,
        })
    })

    test.each([
        ['maps outside a repository take the git metadata of the working folder', {}, GIT_REPO, [EXAMPLE_APP_GIT]],
        ['maps inside a repository keep its git metadata', OTHER_APP_REPO, GIT_REPO, [OTHER_APP_GIT]],
        ['no repository anywhere creates no release', {}, {}, []],
    ])('upload: %s', async (_name, mapsRepository, workingRepository, expectedGit) => {
        const maps = project({ ...mapsRepository, 'build/main.jsbundle.hbc.composed.map': HERMES_COMPOSED_MAP })
        const working = project(workingRepository)

        const result = await runHog(['et', 'upload', join(maps, 'build')], {
            env: { ...TEST_CREDENTIALS, CLAUDECODE: '1' },
            cwd: working,
            useDisk: true,
            respond: (url) => {
                if (url.includes('/error_tracking/releases/hash/')) {
                    return { status: 404, body: { detail: 'Not found.' } }
                }
                if (url.includes('/error_tracking/releases')) {
                    return { status: 201, body: CREATED_RELEASE }
                }
                if (url.endsWith('/bulk_check_upload')) {
                    return { status: 200, body: { chunk_ids_to_upload: [] } }
                }
                return { status: 404, body: { detail: 'Not found.' } }
            },
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        const createdGit = result.requests
            .filter(({ method, url }) => method === 'POST' && url.includes('/error_tracking/releases'))
            .map(({ body }) => ReleaseBody.parse(body).metadata.git)
        expect(createdGit).toEqual(expectedGit)
    })

    test.each([
        ['a ProGuard mapping without a map ID', ['mapping.txt'], EXIT_USAGE, 'map_id_required'],
        ['a file hog cannot place', ['notes.txt'], EXIT_FAILURE, 'unknown_artifact'],
        ['no paths and no posthog.json', [], EXIT_USAGE, 'no_paths'],
        [
            '--force with --skip-on-conflict',
            ['mapping.txt', '--force', '--skip-on-conflict'],
            EXIT_USAGE,
            'usage_error',
        ],
        ['a concurrency below 1', ['mapping.txt', '--concurrency', '0'], EXIT_USAGE, 'usage_error'],
    ])('%s fails with a hint', async (_name, paths, exitCode, code) => {
        const folder = project({ 'mapping.txt': SMALL_MAPPING, 'notes.txt': 'hello' })
        const result = await runHog(['et', 'upload', '--dry-run', ...paths], {
            env: { CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
        })
        expect(result.exitCode).toBe(exitCode)
        expect(result.error()).toMatchObject({ code, hint: expect.any(String) })
    })

    test.each([
        ['a proxy error page', 502, '<html>Bad gateway for BODY_SECRET</html>', '.'],
        [
            'a PostHog error',
            400,
            JSON.stringify({
                type: 'validation_error',
                code: 'invalid',
                detail: 'Release is locked.',
                extra: 'BODY_SECRET',
            }),
            ': Release is locked.',
        ],
    ])('a refused upload start shows only the path and the detail of %s', async (_name, status, body, ending) => {
        const folder = project({
            'posthog.json': JSON.stringify({ errorTracking: { sources: [{ path: 'build', mapId: 'map-1' }] } }),
            'build/mapping.txt': SMALL_MAPPING,
        })

        const result = await runHog(['et', 'upload'], {
            env: { ...TEST_CREDENTIALS, CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
            telemetryToken: 'phc_test',
            respond: (url) => {
                if (url === TELEMETRY) {
                    return { status: 200, body: {} }
                }
                if (url.endsWith('/bulk_check_upload')) {
                    return { status: 200, body: { chunk_ids_to_upload: ['map-1'] } }
                }
                if (url.endsWith('/bulk_start_upload')) {
                    return { status, body }
                }
                return { status: 404, body: { detail: 'Not found.' } }
            },
        })

        expect(result.exitCode).toBe(EXIT_FAILURE)
        expect(result.error()).toMatchObject({
            code: 'upload_start_failed',
            http_status: status,
            message: `PostHog didn't start the upload: PostHog answered ${status} for /api/projects/7/error_tracking/symbol_sets/bulk_start_upload${ending}`,
        })
        expect(result.stderr + result.stdout).not.toContain('BODY_SECRET')
        const event = exception(result)
        expect(event).toMatchObject({
            $exception_fingerprint: `hog:error-tracking upload:upload_start_failed:${status}`,
            error_code: 'upload_start_failed',
            http_status: status,
        })
        expect(JSON.stringify(event)).not.toContain('BODY_SECRET')
    })

    test.each([
        ['a refused lookup', TEST_CREDENTIALS, 403, 404, 'access_denied', 403, 'Settings > Personal API keys'],
        ['a lookup refused to a CI job', IN_FAKE_CI, 403, 404, 'access_denied', 403, 'trusted workload policy'],
        ['a refused creation', TEST_CREDENTIALS, 404, 401, 'access_denied', 401, 'hog auth status'],
        ['a failed lookup', TEST_CREDENTIALS, 500, 404, 'release_lookup_failed', 500, undefined],
        ['a failed creation', TEST_CREDENTIALS, 404, 502, 'release_create_failed', 502, undefined],
    ])(
        'release: %s fails as %s with its HTTP status',
        async (_name, credentials, lookupStatus, createStatus, code, status, hint) => {
            const result = await runHog(['et', 'release', '--release-name', 'app', '--release-version', '1.0.0'], {
                env: { ...credentials, CLAUDECODE: '1' },
                cwd: project({}),
                useDisk: true,
                telemetryToken: 'phc_test',
                respond: (url) => {
                    if (url === TELEMETRY) {
                        return { status: 200, body: {} }
                    }
                    if (url.endsWith('/oauth/token/')) {
                        return { status: 200, body: WORKLOAD_EXCHANGE }
                    }
                    if (url.includes('/error_tracking/releases/hash/')) {
                        return { status: lookupStatus, body: { detail: 'Refused.' } }
                    }
                    return { status: createStatus, body: { detail: 'Refused.' } }
                },
            })

            expect(result.exitCode).toBe(code === 'access_denied' ? EXIT_NEEDS_PERSON : EXIT_FAILURE)
            expect(result.error()).toMatchObject({
                code,
                http_status: status,
                ...(hint && { hint: expect.stringContaining(hint) }),
            })
            expect(exception(result)).toMatchObject({
                $exception_fingerprint: `hog:error-tracking release:${code}:${status}`,
                error_code: code,
                http_status: status,
            })
        }
    )

    function dsymWithBadChecksum(): Buffer {
        const archive = writeZip({ dwarf: 'not really dwarf, but bytes all the same' })
        const central = archive.indexOf(Buffer.from([0x50, 0x4b, 0x01, 0x02]))
        archive.writeUInt32LE((archive.readUInt32LE(central + 16) ^ 1) >>> 0, central + 16)
        return writeSymbolData(SymbolDataType.AppleDsym, archive)
    }

    test.each([
        ['a zip entry whose checksum is wrong', dsymWithBadChecksum, "doesn't match its recorded size and checksum"],
        [
            'a Hermes map that is not UTF-8, by its type rather than as unknown',
            () => writeSymbolData(SymbolDataType.HermesMap, Buffer.from([0xff, 0xfe])),
            'HermesMap whose payload',
        ],
    ])('extract rejects %s', async (_name, build, message) => {
        const folder = project({})
        writeFileSync(join(folder, 'Shop.dSYM'), build())
        const result = await runHog(['et', 'extract', 'Shop.dSYM'], {
            env: { CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
        })
        expect(result.exitCode).toBe(EXIT_FAILURE)
        expect(result.error()).toMatchObject({ code: 'invalid_symbol_set', message: expect.stringContaining(message) })
    })

    test('extract escapes control characters in the file names it prints', async () => {
        const archive = writeZip({ 'evil\u001b]52;c;cGF5\u0007': 'dwarf' })
        const folder = project({})
        writeFileSync(join(folder, 'Shop.dSYM'), writeSymbolData(SymbolDataType.AppleDsym, archive))

        const result = await runHog(['et', 'extract', 'Shop.dSYM'], {
            env: { NO_COLOR: '1' },
            stdoutIsTTY: true,
            cwd: folder,
            useDisk: true,
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.stdout).not.toContain('\u001b')
        expect(result.stdout).toContain('evil\\x1b]52;c;cGF5\\x07')
    })

    test.each([
        ['unterminated markup', '<!DOCTYPE plist'],
        ['an unterminated declaration', ' <?xml version="1.0"'],
        ['an unterminated comment', '  <!-- a comment'],
        [
            'an entity only Object.prototype has',
            '<plist><dict><key>CFBundleName</key><string>&constructor;</string></dict></plist>',
        ],
        ['the toString entity', '<plist><dict><key>CFBundleName</key><string>&toString;</string></dict></plist>'],
    ])('an Info.plist with %s fails to parse', async (_name, plist) => {
        const folder = project({ 'Info.plist': plist })

        const result = await runHog(['et', 'release', '--info-plist', 'Info.plist'], {
            env: { ...TEST_CREDENTIALS, CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
        })

        expect(result.exitCode).toBe(EXIT_FAILURE)
        expect(result.error()).toMatchObject({ code: 'invalid_info_plist' })
    })

    test.each([
        ['a key without access', ['0192f0a0-0000-7000-8000-000000000001'], 403, 'access_denied'],
        ['a ref lookup with a key without access', ['app.js.map'], 403, 'access_denied'],
        ['an ID PostHog does not have', ['0192f0a0-0000-7000-8000-000000000001'], 404, 'symbol_set_not_found'],
    ])('download fails with a hint for %s', async (_name, args, status, code) => {
        const result = await runHog(['et', 'download', ...args], {
            env: { ...TEST_CREDENTIALS, CLAUDECODE: '1' },
            respond: () => ({ status, body: { detail: 'Not allowed.' } }),
        })

        expect(result.exitCode).toBe(EXIT_FAILURE)
        expect(result.error()).toMatchObject({ code, hint: expect.any(String) })
    })

    type StorageReply = () => { status: number; body: unknown }

    function uploadThroughStorage(target: Record<string, unknown>, storageReply: StorageReply): Promise<HogRun> {
        const folder = project({
            'posthog.json': JSON.stringify({ errorTracking: { sources: [{ path: 'build', mapId: 'map-1' }] } }),
            'build/mapping.txt': SMALL_MAPPING,
        })
        return runHog(['et', 'upload'], {
            env: { ...TEST_CREDENTIALS, CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
            telemetryToken: 'phc_test',
            respond: (url) => {
                if (url === TELEMETRY) {
                    return { status: 200, body: {} }
                }
                if (url.startsWith('https://storage.example.com/')) {
                    return storageReply()
                }
                if (url.endsWith('/bulk_check_upload')) {
                    return { status: 200, body: { chunk_ids_to_upload: ['map-1'] } }
                }
                if (url.endsWith('/bulk_start_upload')) {
                    return { status: 200, body: { id_map: { 'map-1': { ...target, symbol_set_id: 'set-1' } } } }
                }
                return { status: 404, body: { detail: 'Not found.' } }
            },
        })
    }

    test.each([
        [
            'a presigned PUT',
            {
                presigned_put_url:
                    'https://storage.example.com/symbolsets/chunk?X-Amz-Credential=ASIAEXAMPLEKEYID%2F20261104%2Fus-east-1%2Fs3%2Faws4_request&X-Amz-Security-Token=SESSIONTOKEN&X-Amz-Signature=SIGNATURE',
            },
            '<Error><Code>SignatureDoesNotMatch</Code><Message>The request signature we calculated does not match the signature you provided.</Message><AWSAccessKeyId>ASIAEXAMPLEKEYID</AWSAccessKeyId><CanonicalRequest>PUT\n/symbolsets/chunk\nX-Amz-Security-Token=SESSIONTOKEN&amp;X-Amz-Signature=SIGNATURE</CanonicalRequest><RequestId>REQ123</RequestId></Error>',
            'Code=SignatureDoesNotMatch RequestId=REQ123',
        ],
        [
            'a presigned POST policy',
            {
                presigned_url: {
                    url: 'https://storage.example.com/symbolsets/chunk',
                    fields: { key: 'symbolsets/chunk', 'x-amz-security-token': 'SESSIONTOKEN' },
                },
            },
            '<Error><Code>AccessDenied</Code><Message>Invalid according to Policy: Policy Condition failed: [eq, $x-amz-security-token, SESSIONTOKEN]</Message><RequestId>REQ123</RequestId></Error>',
            'Code=AccessDenied RequestId=REQ123',
        ],
    ])(
        'an object storage error on %s keeps the presigned credentials out of the error',
        async (_name, target, storageError, summary) => {
            const result = await uploadThroughStorage(target, () => ({ status: 403, body: storageError }))

            expect(result.exitCode).toBe(EXIT_FAILURE)
            expect(result.error()).toMatchObject({
                code: 'storage_upload_failed',
                http_status: 403,
                message: expect.stringContaining(
                    `Object storage answered 403 for https://storage.example.com/symbolsets/chunk (${summary}).`
                ),
            })
            const event = exception(result)
            expect(event).toMatchObject({
                $exception_fingerprint: 'hog:error-tracking upload:storage_upload_failed:403',
                error_code: 'storage_upload_failed',
                http_status: 403,
            })
            expect(JSON.stringify(event)).not.toContain('storage.example.com')
            for (const secret of ['ASIAEXAMPLEKEYID', 'SESSIONTOKEN', 'SIGNATURE']) {
                expect(result.stderr + result.stdout).not.toContain(secret)
                expect(JSON.stringify(event)).not.toContain(secret)
            }
        }
    )

    test('object storage that never answers fails as storage_unreachable, with no HTTP status', async () => {
        const target = { presigned_put_url: 'https://storage.example.com/symbolsets/chunk?X-Amz-Signature=SIGNATURE' }
        const result = await uploadThroughStorage(target, () => {
            throw Object.assign(new Error('Connection reset'), { code: 'ECONNRESET' })
        })

        expect(result.exitCode).toBe(EXIT_FAILURE)
        expect(result.error()).toMatchObject({
            code: 'storage_unreachable',
            message: "hog couldn't upload a symbol set: Connection reset",
        })
        expect(result.error()).not.toHaveProperty('http_status')
        expect(exception(result)).toMatchObject({
            $exception_fingerprint: 'hog:error-tracking upload:storage_unreachable',
            error_code: 'storage_unreachable',
            http_status: null,
        })
    })

    const JVM_PROJECT = {
        'app/build.gradle.kts': '',
        'app/src/main/java/com/example/shop/Cart.java': 'package com.example.shop;\n\nclass Cart {}\n',
        'app/src/main/kotlin/billing/Invoice.kt': 'package com.example.billing\n\nclass Invoice\n',
        'app/src/main/java/com/example/build/Tool.java': 'package com.example.build;\n\nclass Tool {}\n',
        'app/src/test/java/com/example/shop/CartTest.java': 'package com.example.shop;\n\nclass CartTest {}\n',
        'app/src/jvmTest/java/com/example/shop/Cart.java': 'package com.example.shop;\n\nclass Cart { int stub; }\n',
        'app/src/commonTest/kotlin/billing/Invoice.kt': 'package com.example.billing\n\nclass Invoice(val stub: Int)\n',
        'app/build/generated/com/example/Generated.java': 'package com.example;\n\nclass Generated {}\n',
    }
    const JvmBundleOutput = z.object({
        id: z.string(),
        contentHash: z.string(),
        path: z.string(),
        fileCount: z.number(),
    })
    const RELEASE = { id: 'REL-1', hash_id: 'hash', version: 'c0ffee00', project: 'example-app' }

    test('process uploads the JVM sources from posthog.json without a release, then writes their ID and the release ID', async () => {
        const folder = project({
            ...GIT_REPO,
            ...JVM_PROJECT,
            'posthog.json': JSON.stringify({ errorTracking: { sources: [{ path: 'app', kind: 'jvm' }] } }),
            'out/posthog-meta.properties': 'io.posthog.proguard.mapid=from-an-earlier-build\n',
        })
        const bundled = await runHog(['et', 'bundle', 'app/src/main', '--output-dir', 'bundles'], {
            env: { CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
        })
        const bundle = bundled.json(JvmBundleOutput)
        // Cart, Invoice and Tool, whose package folder is named build but holds no build output.
        expect(bundle.fileCount).toBe(3)

        const result = await runHog(['et', 'process', '--meta-out', 'out'], {
            env: { ...TEST_CREDENTIALS, CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
            respond: (url) => {
                if (url.includes('/error_tracking/releases')) {
                    return { status: url.includes('/releases/hash/') ? 404 : 200, body: RELEASE }
                }
                if (url.endsWith('/bulk_check_upload')) {
                    return { status: 200, body: { chunk_ids_to_upload: [] } }
                }
                return { status: 404, body: { detail: 'Not found.' } }
            },
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json(UploadOutput).warnings).toEqual([])
        const check = result.requests.find((request) => request.url.endsWith('/bulk_check_upload'))
        expect(check?.body).toMatchObject({
            symbol_sets: [{ chunk_id: bundle.id, release_id: null, content_hash: bundle.contentHash }],
        })
        expect(readFileSync(join(folder, 'out/posthog-meta.properties'), 'utf8')).toBe(
            `io.posthog.proguard.mapid=${bundle.id}\nio.posthog.release.id=rel-1\n`
        )
    })

    test('upload sends the bundle that bundle wrote, and bundle keeps only its newest bundle in the folder', async () => {
        const folder = project(JVM_PROJECT)
        const bundle = async (): Promise<z.output<typeof JvmBundleOutput>> =>
            (
                await runHog(['et', 'bundle', 'app', '--output-dir', 'bundles'], {
                    env: { CLAUDECODE: '1' },
                    cwd: folder,
                    useDisk: true,
                })
            ).json(JvmBundleOutput)
        const first = await bundle()
        // Cart, Invoice and Tool. The jvmTest and commonTest files share a package and file name
        // with Cart and Invoice, and would take them out of the bundle as ambiguous.
        expect(first.fileCount).toBe(3)
        writeFileSync(join(folder, 'app/src/main/java/com/example/shop/Cart.java'), 'package com.example.shop;\n')
        const second = await bundle()

        const result = await runHog(['et', 'upload', 'bundles', '--dry-run'], {
            env: { CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(second.id).not.toBe(first.id)
        expect(result.json(UploadOutput).warnings).toEqual([expect.stringContaining('--meta-out')])
        expect(result.json(UploadOutput).symbolSets).toEqual([
            expect.objectContaining({
                path: second.path,
                kind: 'jvm',
                chunkId: second.id,
                contentHash: second.contentHash,
            }),
        ])
    })

    test.each([
        ['a failed upload leaves no', [], EXIT_NEEDS_PERSON, false],
        ['a dry run keeps the', ['--dry-run'], EXIT_SUCCESS, true],
    ])('%s posthog-meta.properties from an earlier build', async (_name, flags, exitCode, kept) => {
        const folder = project({
            ...JVM_PROJECT,
            'out/posthog-meta.properties': 'io.posthog.proguard.mapid=from-an-earlier-build\n',
        })
        const result = await runHog(['et', 'process', 'app', '--kind', 'jvm', '--meta-out', 'out', ...flags], {
            env: { CLAUDECODE: '1', HOG_HOME: join(folder, 'no-home') },
            cwd: folder,
            useDisk: true,
        })

        expect(result.exitCode).toBe(exitCode)
        expect(existsSync(join(folder, 'out/posthog-meta.properties'))).toBe(kept)
        expect(result.requests).toEqual([])
    })

    test.each([
        ['upload of a source folder', ['upload', 'app', '--kind', 'jvm'], 'jvm_sources_not_bundled'],
        [
            '--meta-out without a JVM bundle',
            ['upload', 'build', '--map-id', 'map-1', '--meta-out', 'out'],
            'meta_out_needs_one_jvm_bundle',
        ],
    ])('%s fails before any request', async (_name, args, code) => {
        const folder = project({ ...JVM_PROJECT, 'build/mapping.txt': SMALL_MAPPING })
        const result = await runHog(['et', ...args, '--dry-run'], {
            env: { CLAUDECODE: '1' },
            cwd: folder,
            useDisk: true,
        })

        expect(result.exitCode).toBe(EXIT_USAGE)
        expect(result.error()).toMatchObject({ code, hint: expect.any(String) })
        expect(result.requests).toEqual([])
    })

    test.each([
        ['...dSYM', 'linux', 'symbol_set'],
        ['C:\\build\\symbols.bin', 'win32', 'symbols.bin'],
        ['static/chunks/app.js.map', 'linux', 'app'],
    ] as const)('the base name of %s on %s is %s', (reference, platform, expected) => {
        expect(deriveBaseName(reference, platform)).toBe(expected)
    })
})
