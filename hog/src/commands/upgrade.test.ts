import { describe, expect, test } from 'bun:test'
import { createHash } from 'node:crypto'
import { chmodSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { deflateRawSync } from 'node:zlib'

import { EXIT_FAILURE, EXIT_SUCCESS, EXIT_USAGE } from '@/core/errors'
import { replaceExecutables } from '@/core/runtime'
import { readJson, runHog, type FakeRuntimeOptions } from '@/testing'
import { extractAll } from '@/updates/archive'
import type { Manifest } from '@/updates/manifest'

const LATEST = 'https://releases.posthog.com/hog/latest/manifest.json'
const AGENT = { CLAUDECODE: '1' }
// The fake clock starts on 2026-01-01.
const BUILT = '2025-12-20T00:00:00.000Z'
const RUNNING = { version: '1.1.0-alpha.5', date: BUILT }

const BINARY = new TextEncoder().encode('#!/bin/sh\necho new hog\n')
const WORKER = new TextEncoder().encode('#!/bin/sh\necho new worker\n')

function archiveOf(files: Record<string, Uint8Array>): Uint8Array {
    const folder = mkdtempSync(join(tmpdir(), 'hog-upgrade-'))
    for (const [name, contents] of Object.entries(files)) {
        writeFileSync(join(folder, name), contents, { mode: 0o755 })
    }
    const tar = Bun.spawnSync(['tar', '-czf', 'hog.tar.gz', ...Object.keys(files)], { cwd: folder })
    expect(tar.exitCode).toBe(0)
    return new Uint8Array(readFileSync(join(folder, 'hog.tar.gz')))
}

// A zip of deflated entries, the way release/package.ts packs the Windows archives.
function zipOf(files: Record<string, Uint8Array>): Uint8Array {
    const locals: Uint8Array[] = []
    const centrals: Uint8Array[] = []
    let offset = 0
    for (const [name, contents] of Object.entries(files)) {
        const nameBytes = new TextEncoder().encode(name)
        const data = deflateRawSync(contents)
        const crc = Bun.hash.crc32(contents)
        const local = Buffer.alloc(30 + nameBytes.length)
        local.writeUInt32LE(0x04034b50, 0)
        local.writeUInt16LE(8, 8)
        local.writeUInt32LE(crc, 14)
        local.writeUInt32LE(data.length, 18)
        local.writeUInt32LE(contents.length, 22)
        local.writeUInt16LE(nameBytes.length, 26)
        local.set(nameBytes, 30)
        const central = Buffer.alloc(46 + nameBytes.length)
        central.writeUInt32LE(0x02014b50, 0)
        central.writeUInt16LE(8, 10)
        central.writeUInt32LE(crc, 16)
        central.writeUInt32LE(data.length, 20)
        central.writeUInt32LE(contents.length, 24)
        central.writeUInt16LE(nameBytes.length, 28)
        central.writeUInt32LE(offset, 42)
        central.set(nameBytes, 46)
        locals.push(local, data)
        centrals.push(central)
        offset += local.length + data.length
    }
    const directory = Buffer.concat(centrals)
    const end = Buffer.alloc(22)
    end.writeUInt32LE(0x06054b50, 0)
    end.writeUInt16LE(centrals.length, 8)
    end.writeUInt16LE(centrals.length, 10)
    end.writeUInt32LE(directory.length, 12)
    end.writeUInt32LE(offset, 16)
    return new Uint8Array(Buffer.concat([...locals, directory, end]))
}

const ARCHIVE = archiveOf({ hog: BINARY, 'hog-worker': WORKER })
const ARCHIVE_SHA = createHash('sha256').update(ARCHIVE).digest('hex')
const HOG = '/usr/local/bin/hog'
const HOG_WORKER = '/usr/local/bin/hog-worker'

function manifest(version: string, publishedAt: string, extra: Partial<Manifest> = {}): Manifest {
    return {
        schema: 1,
        name: 'hog',
        version,
        tag: `hog/v${version}`,
        publishedAt,
        buildDate: publishedAt,
        baseUrl: `https://releases.posthog.com/hog/v${version}/`,
        mirrorUrl: `https://github.com/PostHog/posthog/releases/download/hog/v${version}/`,
        artifacts: { 'linux-x64': { file: 'hog-linux-x64.tar.gz', sha256: ARCHIVE_SHA, size: ARCHIVE.length } },
        ...extra,
    }
}

function release(latest: Manifest | null, archive: Uint8Array = ARCHIVE): FakeRuntimeOptions['respond'] {
    return (url) => {
        if (latest && (url === LATEST || url.endsWith(`/v${latest.version}/manifest.json`))) {
            return { status: 200, body: latest }
        }
        if (latest && url === `${latest.baseUrl}hog-linux-x64.tar.gz`) {
            return { status: 200, body: archive }
        }
        return { status: 500, body: {} }
    }
}

const NPM_PATH = '/home/test/.nvm/versions/node/v22.0.0/lib/node_modules/@posthog/hog-linux-x64/bin/hog'

const PERSON: FakeRuntimeOptions = { env: { NO_COLOR: '1' }, stdoutIsTTY: true, build: RUNNING }

describe('update notice', () => {
    test.each([
        ['a minor ahead, across prereleases', '0.1.0-alpha.5', true, manifest('0.2.0-alpha.1', '2025-12-21T00:00:00Z')],
        ['published more than 30 days after this build', '0.1.0', true, manifest('0.1.3', '2026-01-25T00:00:00Z')],
        ['a few patches ahead within a month', '0.1.0', false, manifest('0.1.3', '2026-01-10T00:00:00Z')],
        [
            'the next prerelease within a month',
            '0.1.0-alpha.5',
            true,
            manifest('0.1.0-alpha.9', '2026-01-10T00:00:00Z'),
        ],
        ['the same version', '0.1.0-alpha.5', false, manifest('0.1.0-alpha.5', BUILT)],
    ])('%s, running %s: shown %p', async (_name, running, shown, latest) => {
        const result = await runHog(['config', 'schema'], {
            ...PERSON,
            build: { version: running, date: BUILT },
            respond: release(latest),
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.stderr.includes(`hog ${latest.version} is out (you have ${running}).`)).toBe(shown)
    })

    test.each([
        ['an agent', { ...PERSON, env: AGENT }],
        ['a pipe', { ...PERSON, stdoutIsTTY: false }],
        ['CI', { ...PERSON, env: { NO_COLOR: '1', CI: 'true' } }],
        [
            'an npx cache',
            { ...PERSON, execPath: '/home/test/.npm/_npx/1a2b/node_modules/@posthog/hog-linux-x64/bin/hog' },
        ],
        ['a run from source', { ...PERSON, isDevelopment: true }],
        ['a local build', { ...PERSON, build: { version: '1.1.0-alpha' } }],
    ])('is not shown to %s', async (_name, options) => {
        const result = await runHog(['config', 'schema'], { ...options, respond: release(manifest('1.3.0', BUILT)) })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.stderr).not.toContain('is out')
    })

    const OPT_OUTS: [string, FakeRuntimeOptions][] = [
        ['HOG_NO_UPDATE_CHECK', { env: { ...AGENT, HOG_NO_UPDATE_CHECK: '1' } }],
        ['cli.updateCheck: false', { env: AGENT, files: { '/work/posthog.json': '{"cli": {"updateCheck": false}}' } }],
    ]

    test.each(OPT_OUTS)('%s sends no update request, so not even minimumVersion warns', async (_name, optOut) => {
        const latest = manifest('1.3.0', BUILT, { minimumVersion: '1.2.0' })

        const command = await runHog(['config', 'schema'], { ...optOut, build: RUNNING, respond: release(latest) })
        const status = await runHog(['auth', 'status'], { ...optOut, build: RUNNING, respond: release(latest) })

        expect(command.stderr).toBe('')
        expect(status.json()).toMatchObject({ hog: { latest: null, updateAvailable: false } })
        expect(
            [...command.requests, ...status.requests].filter((request) => request.url.includes('releases.posthog.com'))
        ).toEqual([])
    })

    test.each(OPT_OUTS)('%s still lets setup check for the latest version', async (_name, optOut) => {
        const result = await runHog(['setup'], {
            ...optOut,
            build: RUNNING,
            respond: release(manifest('1.1.0-alpha.6', '2025-12-21T00:00:00Z')),
        })

        expect(result.error()).toMatchObject({ code: 'hog_outdated' })
    })

    test('auth status without a home folder still reports the release, from one manifest request', async () => {
        const result = await runHog(['auth', 'status'], {
            env: { ...AGENT, HOG_PERSONAL_API_KEY: 'phx_test', HOG_PROJECT_ID: '42' },
            build: RUNNING,
            noHome: true,
            respond: (url) =>
                url === LATEST
                    ? { status: 200, body: manifest('1.2.0', BUILT) }
                    : url.endsWith('/api/users/@me/')
                      ? { status: 200, body: { email: 'test@example.com' } }
                      : { status: 200, body: { id: 42, name: 'Test project' } },
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json()).toMatchObject({ authenticated: true, hog: { latest: '1.2.0', updateAvailable: true } })
        expect(result.requests.filter((request) => request.url === LATEST)).toHaveLength(1)
    })

    test('waits an hour after a failed check before it asks again', async () => {
        const failed = await runHog(['config', 'schema'], { ...PERSON, respond: release(null) })

        const next = await runHog(['config', 'schema'], {
            ...PERSON,
            files: failed.files,
            respond: release(manifest('1.2.0', BUILT)),
        })

        expect(failed.requests.filter((request) => request.url === LATEST)).toHaveLength(1)
        expect(next.requests.filter((request) => request.url === LATEST)).toHaveLength(0)
    })

    test.each([
        ['--skip-ssl-verification', { ...PERSON }, ['--skip-ssl-verification']],
        ['HOG_SKIP_SSL_VERIFICATION', { ...PERSON, env: { NO_COLOR: '1', HOG_SKIP_SSL_VERIFICATION: '1' } }, []],
    ])('%s sends no update request, because the manifest could not be trusted', async (_name, options, flags) => {
        const result = await runHog(['config', 'schema', ...flags], {
            ...options,
            respond: release(manifest('1.3.0', BUILT)),
        })

        expect(result.requests.filter((request) => request.url.includes('releases.posthog.com'))).toEqual([])
    })

    test('keeps a failed JSON command to one error object on stderr, without the minimumVersion warning', async () => {
        const latest = manifest('1.1.0-alpha.7', BUILT, { minimumVersion: '1.1.0-alpha.6' })

        const result = await runHog(['setup', 'bogus'], { env: AGENT, build: RUNNING, respond: release(latest) })

        expect(result.exitCode).toBe(EXIT_USAGE)
        expect(result.error()).toMatchObject({ code: 'invalid_setup_command' })
        expect(result.stderr.trim().split('\n')).toHaveLength(1)
    })

    test('reads the release at most once a day', async () => {
        const first = await runHog(['config', 'schema'], { ...PERSON, respond: release(manifest('1.2.0', BUILT)) })

        const second = await runHog(['config', 'schema'], { ...PERSON, files: first.files, respond: release(null) })

        expect(first.requests.filter((request) => request.url === LATEST)).toHaveLength(1)
        expect(second.requests.filter((request) => request.url === LATEST)).toHaveLength(0)
        expect(second.stderr).toContain('hog 1.2.0 is out')
    })

    test('a release below minimumVersion warns agents too', async () => {
        const latest = manifest('1.1.0-alpha.7', BUILT, { minimumVersion: '1.1.0-alpha.6' })

        const result = await runHog(['config', 'schema'], { env: AGENT, build: RUNNING, respond: release(latest) })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(readJson(result.stderr)).toEqual({
            warning: {
                code: 'hog_below_minimum_version',
                message: 'hog 1.1.0-alpha.5 has a known problem. Update to 1.1.0-alpha.7.',
                hint: 'Run `hog upgrade`.',
                latest: '1.1.0-alpha.7',
                command: 'hog upgrade',
            },
        })
    })
})

describe('setup on an outdated hog', () => {
    test.each([
        ['a standalone binary', '/usr/local/bin/hog', 'Run `hog upgrade`, then run `hog setup` again.'],
        ['Homebrew', '/opt/homebrew/Cellar/hog/1.1.0/bin/hog', 'Run `brew upgrade hog`, then run `hog setup` again.'],
        ['npm', NPM_PATH, 'Run `npm install -g hog@latest`, then run `hog setup` again.'],
        [
            'npx',
            '/home/test/.npm/_npx/1a2b/node_modules/@posthog/hog-linux-x64/bin/hog',
            'Run `npx hog@latest setup` to use the latest version.',
        ],
    ])('stops with the command for %s, even one patch behind', async (_name, execPath, hint) => {
        const result = await runHog(['setup'], {
            env: AGENT,
            build: RUNNING,
            execPath,
            respond: release(manifest('1.1.0-alpha.6', '2025-12-21T00:00:00Z')),
        })

        expect(result.exitCode).toBe(EXIT_FAILURE)
        expect(result.error()).toMatchObject({ code: 'hog_outdated', latest: '1.1.0-alpha.6', hint })
    })

    test.each([
        ['an npm install carries on, because npm may not have it yet', NPM_PATH, EXIT_SUCCESS],
        ['a standalone binary stops, because the release bucket has it', '/usr/local/bin/hog', EXIT_FAILURE],
    ])('a release out for an hour: %s', async (_name, execPath, exitCode) => {
        const result = await runHog(['setup'], {
            env: AGENT,
            build: RUNNING,
            execPath,
            respond: release(manifest('1.1.0-alpha.6', '2025-12-31T23:00:00Z')),
        })

        expect(result.exitCode).toBe(exitCode)
    })

    test('says to update once, without the notice after the error', async () => {
        const result = await runHog(['setup'], { ...PERSON, respond: release(manifest('1.2.0', BUILT)) })

        expect(result.exitCode).toBe(EXIT_FAILURE)
        expect(result.stderr).toContain('Setup needs the latest hog, 1.2.0')
        expect(result.stderr).not.toContain('is out')
    })

    test('ignores an old cached release when the manifest is out of reach', async () => {
        const twoDaysAgo = Date.UTC(2026, 0, 1) - 2 * 24 * 60 * 60 * 1000
        const cache = { checkedAt: twoDaysAgo, latest: { version: '1.2.0', publishedAt: BUILT } }

        const result = await runHog(['setup'], {
            env: AGENT,
            build: RUNNING,
            files: { '/home/test/.config/hog/update-check.json': JSON.stringify(cache) },
            respond: release(null),
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json()).toMatchObject({ step: 'purpose', hog: { latest: null } })
    })

    test('carries on when the release manifest is out of reach', async () => {
        const result = await runHog(['setup'], { env: AGENT, build: RUNNING, respond: release(null) })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json()).toMatchObject({
            step: 'purpose',
            hog: { version: '1.1.0-alpha.5', latest: null, updateAvailable: false },
        })
    })

    test('asks for a fresh answer, not the daily cache', async () => {
        const anHourAgo = Date.UTC(2026, 0, 1) - 60 * 60 * 1000
        const cache = { checkedAt: anHourAgo, latest: { version: '1.1.0-alpha.5', publishedAt: BUILT } }
        const files = { '/home/test/.config/hog/update-check.json': JSON.stringify(cache) }

        const result = await runHog(['setup'], {
            env: AGENT,
            build: RUNNING,
            files,
            respond: release(manifest('1.1.0-alpha.6', '2025-12-21T00:00:00Z')),
        })

        expect(result.error()).toMatchObject({ code: 'hog_outdated' })
    })

    test('skips the check for a run from source', async () => {
        const result = await runHog(['setup'], {
            env: AGENT,
            build: RUNNING,
            isDevelopment: true,
            respond: release(manifest('1.2.0', BUILT)),
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.requests.filter((request) => request.url === LATEST)).toHaveLength(0)
    })
})

describe('hog upgrade', () => {
    const NEWER = manifest('1.1.0-alpha.8', '2025-12-30T00:00:00Z')

    test.each([
        ['/opt/homebrew/Cellar/hog/1.1.0/bin/hog', 'homebrew'],
        [NPM_PATH, 'npm-global'],
        [
            '/home/test/.local/share/pnpm/global/5/.pnpm/@posthog+hog-linux-x64@1.1.0/node_modules/@posthog/hog-linux-x64/bin/hog',
            'pnpm-global',
        ],
        ['/home/test/.bun/install/global/node_modules/@posthog/hog-linux-x64/bin/hog', 'bun-global'],
        ['/home/test/.npm/_npx/1a2b/node_modules/@posthog/hog-linux-x64/bin/hog', 'npx'],
        ['/tmp/bunx-501-hog@latest/node_modules/@posthog/hog-linux-x64/bin/hog', 'npx'],
        [
            '/work/app/node_modules/.pnpm/@posthog+hog-linux-x64@1.1.0/node_modules/@posthog/hog-linux-x64/bin/hog',
            'project',
        ],
        ['/usr/local/bin/hog', 'standalone'],
    ])('finds how %s was installed', async (execPath, method) => {
        const result = await runHog(['upgrade', '--check'], {
            env: AGENT,
            build: RUNNING,
            execPath,
            respond: release(NEWER),
        })

        expect(result.json()).toMatchObject({ action: 'available', method })
    })

    test('counts a binary in the folder the install script recorded as a script install', async () => {
        const result = await runHog(['upgrade', '--check'], {
            env: AGENT,
            build: RUNNING,
            execPath: '/home/test/.local/bin/hog',
            files: {
                '/home/test/.config/hog/install.json': '{"method": "script", "install_dir": "/home/test/.local/bin"}',
            },
            respond: release(NEWER),
        })

        expect(result.json()).toMatchObject({ method: 'script', command: 'hog upgrade' })
    })

    test('replaces its own binary and hog-worker with the verified build', async () => {
        const result = await runHog(['upgrade'], { env: AGENT, build: RUNNING, respond: release(NEWER) })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json()).toMatchObject({ action: 'upgraded', current: '1.1.0-alpha.5', latest: '1.1.0-alpha.8' })
        expect(result.executables).toEqual({ [HOG_WORKER]: WORKER, [HOG]: BINARY })
    })

    test('replaces only hog when the release has no hog-worker', async () => {
        const archive = archiveOf({ hog: BINARY })
        const artifact = {
            file: 'hog-linux-x64.tar.gz',
            sha256: createHash('sha256').update(archive).digest('hex'),
            size: archive.length,
        }
        const older = manifest(NEWER.version, NEWER.publishedAt, { artifacts: { 'linux-x64': artifact } })

        const result = await runHog(['upgrade'], { env: AGENT, build: RUNNING, respond: release(older, archive) })

        expect(result.json()).toMatchObject({ action: 'upgraded' })
        expect(result.executables).toEqual({ [HOG]: BINARY })
    })

    function installed(version: string | undefined): string {
        const folder = mkdtempSync(join(tmpdir(), 'hog-installed-'))
        if (version !== undefined) {
            const hello = JSON.stringify({ type: 'hello', protocol: 1, version })
            writeFileSync(join(folder, 'hog-worker'), `#!/bin/sh\necho '${hello}'\ncat > /dev/null\n`)
            chmodSync(join(folder, 'hog-worker'), 0o755)
        }
        return join(folder, 'hog')
    }

    test.skipIf(process.platform === 'win32').each([
        ['installs hog again when it has no hog-worker', undefined, 'repaired'],
        ['installs hog again when its hog-worker is from another release', '1.1.0-alpha.4', 'repaired'],
        ['changes nothing when its hog-worker is from this release', RUNNING.version, 'up_to_date'],
    ])('%s', async (_name, worker, action) => {
        const execPath = installed(worker)

        const result = await runHog(['upgrade'], {
            env: AGENT,
            build: RUNNING,
            execPath,
            respond: release(manifest(RUNNING.version, BUILT)),
        })

        expect(result.json()).toMatchObject({ action })
        expect(result.executables).toEqual(
            action === 'repaired' ? { [join(execPath, '..', 'hog-worker')]: WORKER, [execPath]: BINARY } : {}
        )
    })

    test.skipIf(process.platform === 'win32').each([
        ['fails without a hog-worker', undefined, EXIT_FAILURE],
        ['fails with the hog-worker of another release', '1.1.0-alpha.4', EXIT_FAILURE],
        ['passes with its own hog-worker', RUNNING.version, EXIT_SUCCESS],
    ])('the install check of `hog --version` %s', async (_name, worker, exitCode) => {
        const result = await runHog(['--version'], {
            env: { HOG_CHECK_INSTALL: '1' },
            build: RUNNING,
            execPath: installed(worker),
        })

        expect(result.exitCode).toBe(exitCode)
        expect(result.stdout !== '').toBe(exitCode === EXIT_SUCCESS)
    })

    test.skipIf(process.platform === 'win32')(
        'keeps the old hog-worker when hog itself cannot be replaced',
        async () => {
            const folder = mkdtempSync(join(tmpdir(), 'hog-replace-'))
            writeFileSync(join(folder, 'hog-worker'), 'old worker')
            // A folder where hog should be: nothing can take its place.
            mkdirSync(join(folder, 'hog', 'inside'), { recursive: true })

            const failure = await replaceExecutables([
                { path: join(folder, 'hog-worker'), contents: WORKER },
                { path: join(folder, 'hog'), contents: BINARY },
            ]).catch((error: unknown) => error)

            expect(failure).toBeInstanceOf(Error)
            expect(readFileSync(join(folder, 'hog-worker'), 'utf8')).toBe('old worker')
            expect(readdirSync(folder).sort()).toEqual(['hog', 'hog-worker'])
        }
    )

    const TAMPERED = new Uint8Array(ARCHIVE)
    TAMPERED.set([TAMPERED.at(-1)! ^ 0xff], TAMPERED.length - 1)
    const SIZE_OFF = {
        artifacts: { 'linux-x64': { file: 'hog-linux-x64.tar.gz', sha256: ARCHIVE_SHA, size: ARCHIVE.length - 1 } },
    }

    test.each([
        ['its checksum', NEWER, TAMPERED],
        ['its size', manifest(NEWER.version, NEWER.publishedAt, SIZE_OFF), ARCHIVE],
    ])('leaves the binary alone when the archive does not match %s', async (_name, latest, archive) => {
        const result = await runHog(['upgrade'], { env: AGENT, build: RUNNING, respond: release(latest, archive) })

        expect(result.error()).toMatchObject({ code: 'checksum_mismatch' })
        expect(result.executables).toEqual({})
    })

    const elsewhere = (baseUrl: string): Partial<Manifest> => ({ baseUrl })

    test.each([
        ['another host', elsewhere('https://releases.example.com/hog/v1.1.0-alpha.8/'), 'untrusted_release_url'],
        ['a look-alike host', elsewhere('https://releases.posthog.com.example.com/hog/'), 'untrusted_release_url'],
        [
            'a path out of the release folder',
            elsewhere('https://releases.posthog.com/hog/../x/'),
            'untrusted_release_url',
        ],
        [
            'another GitHub repository',
            { mirrorUrl: 'https://github.com/example/posthog/releases/download/hog/v1.1.0-alpha.8/' },
            'untrusted_release_url',
        ],
        [
            'an archive larger than any build',
            { artifacts: { 'linux-x64': { file: 'hog-linux-x64.tar.gz', sha256: ARCHIVE_SHA, size: 2 ** 40 } } },
            'invalid_release_manifest',
        ],
    ])('downloads nothing when the manifest names %s', async (_name, extra, code) => {
        const latest = manifest('1.1.0-alpha.8', '2025-12-30T00:00:00Z', extra)

        const result = await runHog(['upgrade'], { env: AGENT, build: RUNNING, respond: release(latest) })

        expect(result.error()).toMatchObject({ code })
        expect(result.requests.filter((request) => request.url.endsWith('.tar.gz'))).toEqual([])
        expect(result.executables).toEqual({})
    })

    test.each([
        ['trusts an https release folder', 'https://hog-mirror.example.com/releases', { action: 'upgraded' }, true],
        [
            'refuses a plain http one',
            'http://hog-mirror.example.com/releases',
            { code: 'untrusted_release_url' },
            false,
        ],
    ])('HOG_RELEASES_URL: %s', async (_name, mirror, expected, replaced) => {
        const latest = manifest('1.1.0-alpha.8', '2025-12-30T00:00:00Z', elsewhere(`${mirror}/v1.1.0-alpha.8/`))

        const result = await runHog(['upgrade'], {
            env: { ...AGENT, HOG_RELEASES_URL: mirror },
            build: RUNNING,
            respond: (url) =>
                url === `${mirror}/latest/manifest.json`
                    ? { status: 200, body: latest }
                    : url === `${latest.baseUrl}hog-linux-x64.tar.gz`
                      ? { status: 200, body: ARCHIVE }
                      : { status: 500, body: {} },
        })

        expect(result.exitCode === 0 ? result.json() : result.error()).toMatchObject(expected)
        expect(HOG in result.executables).toBe(replaced)
    })

    const HALF_OF_LIMIT = new Uint8Array(300).fill(65)
    test.each([
        ['a tar.gz that unpacks to more than the limit', ARCHIVE, 'hog-linux-x64.tar.gz'],
        [
            'a zip whose entries add up to more than the limit',
            zipOf({ 'hog.exe': HALF_OF_LIMIT, 'hog-worker.exe': HALF_OF_LIMIT }),
            'hog-windows-x64.zip',
        ],
    ])('refuses %s', (_name, archive, name) => {
        expect(() => extractAll(archive, name, 512)).toThrow('it unpacks to more than 512 bytes')
    })

    test('installs the version --version names', async () => {
        const pinned = manifest('1.1.0-alpha.2', '2025-12-01T00:00:00Z')

        const result = await runHog(['upgrade', '--version', 'v1.1.0-alpha.2'], {
            env: AGENT,
            build: RUNNING,
            respond: release(pinned),
        })

        expect(result.requests.map((request) => request.url)).toContain(
            'https://releases.posthog.com/hog/v1.1.0-alpha.2/manifest.json'
        )
        expect(result.json()).toMatchObject({ action: 'upgraded', latest: '1.1.0-alpha.2' })
    })

    const BREW = { build: RUNNING, execPath: '/opt/homebrew/Cellar/hog/1.1.0/bin/hog', respond: release(NEWER) }

    test.each([
        ['an agent', ['upgrade'], { ...BREW, env: AGENT }],
        ['a person with --raw, so stdout stays JSON', ['upgrade', '--raw'], { ...PERSON, ...BREW, answers: [] }],
    ])('Homebrew: %s gets the command and hog runs nothing', async (_name, argv, options) => {
        const result = await runHog(argv, options)

        expect(result.commands).toEqual([])
        expect(result.json()).toMatchObject({ action: 'run_command', command: 'brew upgrade hog' })
    })

    test.each([
        ['says yes runs it', ['yes'], 'Updated hog to 1.1.0-alpha.8', [['brew', 'upgrade', 'hog']]],
        ['says no runs nothing', ['no'], 'Homebrew manages this copy', []],
    ])('Homebrew: a person who %s', async (_name, answers, stdout, commands) => {
        const result = await runHog(['upgrade'], { ...PERSON, ...BREW, answers })

        expect(result.commands).toEqual(commands)
        expect(result.executables).toEqual({})
        expect(result.stdout).toContain(stdout)
    })

    test('refuses a version pin for Homebrew, which installs only the latest', async () => {
        const result = await runHog(['upgrade', '--version', '1.1.0-alpha.2'], { ...BREW, env: AGENT })

        expect(result.error()).toMatchObject({ code: 'version_pin_unsupported' })
        expect(result.requests.filter((request) => request.url.includes('releases.posthog.com'))).toEqual([])
    })

    test('refuses to run with TLS verification off, and sends no request', async () => {
        const result = await runHog(['upgrade'], {
            env: { ...AGENT, HOG_SKIP_SSL_VERIFICATION: '1' },
            build: RUNNING,
            respond: release(NEWER),
        })

        expect(result.error()).toMatchObject({ code: 'upgrade_needs_tls' })
        expect(result.requests.filter((request) => request.url.includes('releases.posthog.com'))).toEqual([])
    })

    test.each([
        ['/home/test/.npm/_npx/1a2b/node_modules/@posthog/hog-linux-x64/bin/hog', 'npx'],
        ['/work/app/node_modules/@posthog/hog-linux-x64/bin/hog', 'project'],
    ])('runs nothing for a copy in %s', async (execPath) => {
        const result = await runHog(['upgrade'], { ...PERSON, answers: [], execPath, respond: release(NEWER) })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.commands).toEqual([])
        expect(result.executables).toEqual({})
    })

    test.skipIf(process.platform === 'win32')('says so when hog is the latest version', async () => {
        const result = await runHog(['upgrade'], {
            ...PERSON,
            execPath: installed(RUNNING.version),
            respond: release(manifest('1.1.0-alpha.5', BUILT)),
        })

        expect(result.stdout).toContain('hog 1.1.0-alpha.5 is the latest version')
        expect(result.executables).toEqual({})
    })
})

describe('release channels', () => {
    const BETA = 'https://releases.posthog.com/hog/beta/manifest.json'
    const CHANNEL_FILE = '/home/test/.config/hog/channel.json'
    const STABLE_RELEASE = manifest('0.1.0', '2025-12-30T00:00:00Z')
    const BETA_RELEASE = manifest('0.2.0-beta.1', '2025-12-30T00:00:00Z')
    const ON_BETA = { [CHANNEL_FILE]: '{"channel": "beta"}' }

    function releases(): FakeRuntimeOptions['respond'] {
        return (url) => {
            if (url === LATEST) {
                return { status: 200, body: STABLE_RELEASE }
            }
            if (url === BETA) {
                return { status: 200, body: BETA_RELEASE }
            }
            if (url === `${BETA_RELEASE.baseUrl}hog-linux-x64.tar.gz`) {
                return { status: 200, body: ARCHIVE }
            }
            return { status: 500, body: {} }
        }
    }

    const manifestRequests = (result: { requests: { url: string }[] }): string[] =>
        result.requests.map((request) => request.url).filter((url) => url.endsWith('manifest.json'))

    test('--channel beta installs the latest prerelease and remembers the channel', async () => {
        const result = await runHog(['upgrade', '--channel', 'beta'], {
            env: AGENT,
            build: { version: '0.1.0', date: BUILT },
            respond: releases(),
        })

        expect(result.json()).toMatchObject({
            action: 'upgraded',
            channel: 'beta',
            switchedChannel: true,
            latest: '0.2.0-beta.1',
        })
        expect(result.executables).toEqual({ [HOG_WORKER]: WORKER, [HOG]: BINARY })
        expect(readJson(result.files[CHANNEL_FILE] ?? '')).toEqual({ channel: 'beta' })
    })

    test('--check --channel beta reports the prerelease and changes nothing', async () => {
        const result = await runHog(['upgrade', '--check', '--channel', 'beta'], {
            env: AGENT,
            build: { version: '0.1.0', date: BUILT },
            respond: releases(),
        })

        expect(result.json()).toMatchObject({ action: 'available', channel: 'beta', switchedChannel: false })
        expect(result.files[CHANNEL_FILE]).toBeUndefined()
    })

    test('the daily check on beta reads the beta manifest, not a cached stable answer', async () => {
        const anHourAgo = Date.UTC(2026, 0, 1) - 60 * 60 * 1000
        const stableCache = { checkedAt: anHourAgo, latest: { version: '0.1.0', publishedAt: BUILT } }

        const result = await runHog(['config', 'schema'], {
            ...PERSON,
            build: { version: '0.2.0-beta.0', date: BUILT },
            files: { ...ON_BETA, '/home/test/.config/hog/update-check.json': JSON.stringify(stableCache) },
            respond: releases(),
        })

        expect(manifestRequests(result)).toEqual([BETA])
        expect(result.stderr).toContain('hog 0.2.0-beta.1 is out (you have 0.2.0-beta.0). Run `hog upgrade` to update.')
    })

    test('npm on beta installs the exact version, since its beta tag can trail a stable release', async () => {
        const result = await runHog(['upgrade'], {
            env: AGENT,
            build: { version: '0.1.0', date: BUILT },
            execPath: NPM_PATH,
            files: ON_BETA,
            respond: releases(),
        })

        expect(result.json()).toMatchObject({ action: 'run_command', command: 'npm install -g hog@0.2.0-beta.1' })
    })

    const HOMEBREW = '/opt/homebrew/Cellar/hog/0.1.0/bin/hog'

    test('Homebrew refuses beta', async () => {
        const result = await runHog(['upgrade', '--channel', 'beta'], {
            env: AGENT,
            build: RUNNING,
            execPath: HOMEBREW,
            respond: releases(),
        })

        expect(result.error()).toMatchObject({ code: 'channel_unsupported' })
        expect(result.files[CHANNEL_FILE]).toBeUndefined()
    })

    test('a Homebrew copy follows stable even when beta was chosen for another copy', async () => {
        const result = await runHog(['upgrade', '--check'], {
            env: AGENT,
            build: { version: '0.0.9', date: BUILT },
            execPath: HOMEBREW,
            files: ON_BETA,
            respond: releases(),
        })

        expect(new Set(manifestRequests(result))).toEqual(new Set([LATEST]))
        expect(result.json()).toMatchObject({ channel: 'stable', latest: '0.1.0' })
    })

    test('--channel stable keeps a newer prerelease and says how to go back now', async () => {
        const result = await runHog(['upgrade', '--channel', 'stable'], {
            ...PERSON,
            build: { version: '0.2.0-beta.1', date: BUILT },
            files: ON_BETA,
            respond: releases(),
        })

        expect(result.stdout).toContain('Switched to stable releases')
        expect(result.stdout).not.toContain('is the latest stable version')
        expect(result.stdout).toContain('Run hog upgrade --version 0.1.0 to go back to 0.1.0 now.')
        expect(result.executables).toEqual({})
        expect(readJson(result.files[CHANNEL_FILE] ?? '')).toEqual({ channel: 'stable' })
    })
})
