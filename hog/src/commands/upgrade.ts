import { createHash } from 'node:crypto'
import { posix, win32 } from 'node:path'
import { z } from 'zod'

import { defineCommand } from '@/core/command'
import { HogError } from '@/core/errors'
import { escapeControls, type Output } from '@/core/output'
import type { Runtime } from '@/core/runtime'
import { parseOrThrow, type ParseFailure } from '@/core/schema'
import { checkWorker } from '@/error-tracking/worker'
import { brokenArchive, extractAll } from '@/updates/archive'
import { type Channel, CHANNELS, channelFor, readChannel, writeChannel } from '@/updates/channel'
import { rememberRelease, upgradeCommandFor } from '@/updates/check'
import {
    detectInstallMethod,
    type InstallKind,
    type InstallMethod,
    selfUpdates,
    upgradeCommand,
} from '@/updates/install-method'
import { type Artifact, fetchManifest, type Manifest } from '@/updates/manifest'
import { GITHUB_REPOSITORY, releasesUrl } from '@/updates/release-urls'
import { binaryName, targetFor } from '@/updates/targets'
import { isNewer, parseVersion } from '@/updates/version'

const VersionOption = z
    .string()
    .trim()
    .transform((text) => text.replace(/^v/, ''))
    .refine((text) => parseVersion(text) !== undefined, { error: 'Pass a version like 0.1.2.' })

const ChannelOption = z.enum(CHANNELS, { error: 'Pass stable or beta.' })

type Action = 'upgraded' | 'repaired' | 'ran' | 'declined' | 'run_command' | 'explain' | 'up_to_date' | 'available'

interface UpgradeResult {
    action: Action
    channel: Channel
    switchedChannel: boolean
    current: string
    latest: string
    updateAvailable: boolean
    method: InstallKind
    path: string
    project: string | null
    command: string | null
}

const PACKAGE_MANAGERS: readonly InstallKind[] = ['homebrew', 'npm-global', 'pnpm-global', 'bun-global']
const MAX_ARCHIVE_BYTES = 512 * 1024 * 1024

const MANAGER_NAMES: Partial<Record<InstallKind, string>> = {
    homebrew: 'Homebrew',
    'npm-global': 'npm',
    'pnpm-global': 'pnpm',
    'bun-global': 'bun',
}

// The checksum comes from the same manifest as the URLs, so the URLs must point at a PostHog release
// location, or whoever wrote the manifest could serve any binary with a matching checksum.
function trustedDownloadUrls(runtime: Runtime, manifest: Manifest, artifact: Artifact): string[] {
    const trusted = [`${releasesUrl(runtime)}/`, `https://github.com/${GITHUB_REPOSITORY}/releases/download/`]
        .map((prefix) => URL.parse(prefix)?.href)
        .filter((prefix) => prefix !== undefined)
    return [manifest.baseUrl, manifest.mirrorUrl].map((base) => {
        const url = URL.parse(`${base}${artifact.file}`)
        if (url?.protocol !== 'https:' || !trusted.some((prefix) => url.href.startsWith(prefix))) {
            throw new HogError(
                'untrusted_release_url',
                `The release manifest points at ${escapeControls(base)}, which isn't a PostHog release location, so hog left your install as it was.`,
                'Run `hog upgrade` again in a few minutes. If it fails again, reinstall with the install script.'
            )
        }
        return url.href
    })
}

// Stops one chunk past the expected size, so a larger body fails the size check without being held whole.
async function readAtMost(response: Response, limit: number): Promise<Uint8Array> {
    const chunks: Uint8Array[] = []
    let total = 0
    if (response.body) {
        for await (const chunk of response.body) {
            chunks.push(chunk)
            total += chunk.length
            if (total > limit) {
                break
            }
        }
    }
    return Buffer.concat(chunks, Math.min(total, limit + 1))
}

async function download(runtime: Runtime, urls: string[], size: number): Promise<Uint8Array> {
    for (const url of urls) {
        try {
            const response = await runtime.fetch(url, { timeoutMs: 300_000, skipRateLimit: true })
            if (response.ok) {
                return await readAtMost(response, size)
            }
        } catch {}
    }
    throw new HogError(
        'download_failed',
        `hog couldn't download ${urls[0]}.`,
        'Check your connection and run `hog upgrade` again.'
    )
}

function sha256(bytes: Uint8Array): string {
    return createHash('sha256').update(bytes).digest('hex')
}

async function replaceSelf(runtime: Runtime, method: InstallMethod, manifest: Manifest): Promise<void> {
    const target = targetFor(runtime.platform, runtime.arch, await runtime.isMusl())
    const artifact: Artifact | undefined = target && manifest.artifacts[target.id]
    if (!target || !artifact) {
        throw new HogError(
            'no_build_for_platform',
            `hog ${manifest.version} has no build for ${runtime.platform} on ${runtime.arch}.`,
            'See https://github.com/PostHog/posthog/tree/master/hog for the supported platforms.'
        )
    }

    const urls = trustedDownloadUrls(runtime, manifest, artifact)
    if (artifact.size > MAX_ARCHIVE_BYTES) {
        throw new HogError(
            'invalid_release_manifest',
            `The release manifest says ${artifact.file} is ${artifact.size} bytes, more than any hog build, so hog left your install as it was.`,
            'Run `hog upgrade` again in a few minutes. If it fails again, reinstall with the install script.'
        )
    }
    const archive = await download(runtime, urls, artifact.size)
    if (archive.length !== artifact.size || sha256(archive) !== artifact.sha256) {
        throw new HogError(
            'checksum_mismatch',
            `${artifact.file} doesn't match the size or checksum in the release manifest, so hog left your install as it was.`,
            'Run `hog upgrade` again. If it fails again, reinstall with the install script.'
        )
    }

    const files = extractAll(archive, artifact.file)
    const binary = files.get(binaryName(target))
    if (!binary) {
        throw brokenArchive(`it has no ${binaryName(target)}`)
    }
    files.delete(binaryName(target))
    // The paths follow the platform hog runs on, not the one of this code.
    const path = runtime.platform === 'win32' ? win32 : posix
    try {
        await runtime.replaceExecutables([
            ...[...files].map(([name, contents]) => ({ path: path.join(path.dirname(method.path), name), contents })),
            { path: method.path, contents: binary },
        ])
    } catch (error) {
        const code = (error as NodeJS.ErrnoException).code
        if (code === 'EACCES' || code === 'EPERM') {
            throw new HogError(
                'upgrade_not_permitted',
                `hog can't replace ${method.path}: you don't have permission to write there.`,
                'Run `hog upgrade` as the user who installed hog, or reinstall hog in a folder you own with the install script.'
            )
        }
        throw error
    }
}

function switchedEffect(result: UpgradeResult): string[] {
    return result.switchedChannel ? [`Switched to ${result.channel} releases`] : []
}

// Moving to stable never installs an older version, so a prerelease stays until a newer stable release.
function stayNotes(result: UpgradeResult, out: Pick<Output, 'style'>): string[] {
    if (result.channel !== 'stable' || result.current === result.latest) {
        return []
    }
    return [
        `hog stays on ${result.current} until a newer stable release is out. Run ${out.style(`hog upgrade --version ${result.latest}`, 'bold')} to go back to ${result.latest} now.`,
    ]
}

export default defineCommand({
    description: 'Update hog to the latest version',
    options: {
        check: { type: 'boolean', description: 'Only report whether a newer version exists, and change nothing' },
        version: {
            type: 'string',
            placeholder: 'version',
            parse: (raw: string, failure: ParseFailure) => parseOrThrow(VersionOption, raw, failure),
            description: 'Install this version instead of the latest one',
        },
        channel: {
            type: 'string',
            placeholder: 'channel',
            parse: (raw: string, failure: ParseFailure) => parseOrThrow(ChannelOption, raw, failure),
            description: 'Follow stable or beta releases from now on. beta gets prereleases too',
        },
    },
    writes: true,
    notes: [
        'hog never updates itself on its own. It replaces its own binary and hog-worker, the program next to it, only when the install script put them there or you downloaded them yourself.',
        'A copy that Homebrew, npm, pnpm or bun installed updates through that package manager: at a terminal hog asks, then runs its command. Agents get the command to run.',
        'hog follows stable releases unless you pass --channel beta, which it remembers for every later upgrade and update check. Homebrew gets only stable releases.',
    ].join('\n'),
    examples: ['hog upgrade', 'hog upgrade --check', 'hog upgrade --version 0.1.2', 'hog upgrade --channel beta'],

    async run({ options, ctx }): Promise<UpgradeResult> {
        const { runtime } = ctx
        if (ctx.globals.skipSslVerification) {
            throw new HogError(
                'upgrade_needs_tls',
                "hog upgrade doesn't run with TLS verification off, because it couldn't trust what it downloads.",
                'Run it without --skip-ssl-verification and HOG_SKIP_SSL_VERIFICATION.'
            )
        }
        const method = await detectInstallMethod(runtime)
        if (options.version !== undefined && method.kind === 'homebrew') {
            throw new HogError(
                'version_pin_unsupported',
                'Homebrew installs only the latest hog, so --version does nothing for this copy.',
                'Run `brew upgrade hog` for the latest version, or install with the install script to pick a version.'
            )
        }
        if (options.channel === 'beta' && method.kind === 'homebrew') {
            throw new HogError(
                'channel_unsupported',
                "Homebrew gets only stable releases of hog, so this copy can't follow beta.",
                'Install hog with the install script or npm to follow beta.'
            )
        }
        const chosen = await readChannel(runtime)
        const channel = channelFor(method, options.channel ?? chosen)
        const manifest = await fetchManifest(runtime, { version: options.version, channel })
        const switchedChannel = options.channel !== undefined && options.channel !== chosen && !options.check
        if (switchedChannel) {
            await writeChannel(runtime, channel)
        }
        if (options.version === undefined) {
            await rememberRelease(runtime, manifest, channel)
        }

        const current = runtime.build.version
        const updateAvailable =
            options.version === undefined ? isNewer(manifest.version, current) : manifest.version !== current
        const command =
            options.version === undefined
                ? upgradeCommandFor(method, channel, manifest.version)
                : upgradeCommand(method, options.version)
        const result = (action: Action, ran?: string | null): UpgradeResult => ({
            action,
            channel,
            switchedChannel,
            current,
            latest: manifest.version,
            updateAvailable,
            method: method.kind,
            path: method.path,
            project: method.project ?? null,
            command: ran === undefined ? (command ?? null) : ran,
        })

        if (!updateAvailable) {
            // An older hog replaces only itself, so the files next to this one can be missing or from that release.
            const intact =
                options.check ||
                !selfUpdates(method) ||
                manifest.version !== current ||
                (await checkWorker({ ...runtime, execPath: method.path }).then(
                    () => true,
                    () => false
                ))
            if (!intact) {
                await replaceSelf(runtime, method, manifest)
                return result('repaired', null)
            }
            return result('up_to_date', null)
        }
        if (options.check) {
            return result('available')
        }

        if (selfUpdates(method)) {
            await replaceSelf(runtime, method, manifest)
            return result('upgraded', null)
        }

        if (PACKAGE_MANAGERS.includes(method.kind) && command) {
            const prompts = ctx.prompts
            if (!prompts || ctx.globals.raw) {
                return result('run_command')
            }
            if (!(await prompts.confirm(`Run ${command}?`))) {
                return result('declined')
            }
            const exitCode = await runtime.runCommand(command.split(' '))
            if (exitCode !== 0) {
                throw new HogError(
                    'upgrade_command_failed',
                    `\`${command}\` exited with code ${exitCode}.`,
                    'Read its output above, fix the problem, and run the command yourself.'
                )
            }
            return result('ran')
        }

        return result('explain')
    },

    human({ result, out }) {
        const command = result.command ? out.style(result.command, 'bold') : ''
        const path = escapeControls(result.path)
        const available = `hog ${result.latest} is available. You have ${result.current}.`
        switch (result.action) {
            case 'up_to_date':
                if (result.switchedChannel) {
                    out.report({
                        result: `Switched to ${result.channel} releases`,
                        effects:
                            result.current === result.latest
                                ? [`hog ${result.current} is the latest ${result.channel} version`]
                                : [],
                        notes: stayNotes(result, out),
                    })
                    return
                }
                out.report({ status: 'unchanged', result: `hog ${result.current} is the latest version` })
                return
            case 'upgraded':
                out.report({
                    result: `Updated hog from ${result.current} to ${result.latest}`,
                    effects: [...switchedEffect(result), `Replaced ${path}`],
                })
                return
            case 'repaired':
                out.report({
                    result: `Installed hog ${result.current} again, because the files next to it didn't match it`,
                    effects: [`Replaced ${path}`],
                })
                return
            case 'ran':
                out.report({
                    result: `Updated hog to ${result.latest}`,
                    effects: [...switchedEffect(result), `Ran ${command}`],
                })
                return
            case 'available':
                out.report({ status: 'unchanged', result: available, notes: [`Run ${command} to update.`] })
                return
            case 'declined':
            case 'run_command':
                out.report({
                    status: 'unchanged',
                    result: available,
                    notes: [
                        `${MANAGER_NAMES[result.method] ?? 'A package manager'} manages this copy. Update it with ${command}`,
                    ],
                })
                return
            case 'explain':
                out.report({
                    status: 'unchanged',
                    result: available,
                    notes: [
                        result.method === 'npx'
                            ? `This copy is in a package runner's cache at ${path}. Run ${command} to use the latest version.`
                            : result.method === 'project'
                              ? `This copy is a dependency of ${escapeControls(result.project ?? '')}. Update the hog dependency in its package.json.`
                              : 'This copy runs from source. Pull the latest changes instead.',
                    ],
                })
        }
    },

    agent({ result, out }) {
        out.json(result)
    },

    telemetry: ({ result }) => ({
        upgrade_action: result.action,
        upgrade_method: result.method,
        upgrade_channel: result.channel,
    }),
})
