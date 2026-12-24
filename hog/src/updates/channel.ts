import { z } from 'zod'

import { parseJsonOrUndefined } from '@/core/json'
import { hogFile } from '@/core/paths'
import type { Runtime } from '@/core/runtime'

import type { InstallMethod } from './install-method'

// stable gets only stable releases. beta gets prereleases and every stable release newer than them.
export const CHANNELS = ['stable', 'beta'] as const
export type Channel = (typeof CHANNELS)[number]

// In hog's own folder rather than posthog.json: one binary serves every folder, so a channel per
// project would switch that binary back and forth.
const CHANNEL_FILE = 'channel.json'

const ChannelFile = z.object({ channel: z.enum(CHANNELS) })

export async function readChannel(runtime: Runtime): Promise<Channel> {
    try {
        return (
            parseJsonOrUndefined(await runtime.readFile(hogFile(runtime, CHANNEL_FILE)), ChannelFile)?.channel ??
            'stable'
        )
    } catch {
        return 'stable'
    }
}

export async function writeChannel(runtime: Runtime, channel: Channel): Promise<void> {
    await runtime.writePrivateFile(hogFile(runtime, CHANNEL_FILE), `${JSON.stringify({ channel })}\n`)
}

// Homebrew has one formula, which only stable releases move, so its copy follows stable.
export function channelFor(method: Pick<InstallMethod, 'kind'>, chosen: Channel): Channel {
    return method.kind === 'homebrew' ? 'stable' : chosen
}
