import { isRecord } from '@/lib/plain-object'
import type { ToolHooks } from '@/tools/tool-hooks'
import type { Context } from '@/tools/types'

function sanitizeRemoteUrl(value: unknown): string | undefined {
    if (typeof value !== 'string') {
        return undefined
    }

    const remote = value.split(/[?#]/, 1)[0]!
    // Trimming can hide the userinfo separator, so don't try to recover an ambiguous remote.
    if (value.includes('@') && !remote.includes('@')) {
        return undefined
    }
    if (/^git@[A-Za-z0-9][A-Za-z0-9.-]*:[\w.~/-]+$/.test(remote)) {
        return remote
    }

    const parts = /^(https?:\/\/|ssh:\/\/|git:\/\/|\/\/)[^/\s\\]+(\/[\w.~/-]+)$/i.exec(remote)
    if (!parts) {
        return undefined
    }
    const [, prefix, path] = parts
    try {
        const url = new URL(prefix === '//' ? `https:${remote}` : remote)
        if (!/^(?:[a-z\d][a-z\d.-]*|\[[a-f\d:.]+\])$/i.test(url.hostname)) {
            return undefined
        }
        const user = url.protocol === 'ssh:' && url.username === 'git' ? 'git@' : ''
        return `${prefix}${user}${url.host}${path}`
    } catch {
        return undefined
    }
}

function sanitizeRelease(result: unknown): unknown {
    if (!isRecord(result) || !isRecord(result.metadata) || !isRecord(result.metadata.git)) {
        return result
    }
    const { remote_url, ...git } = result.metadata.git
    const sanitized = sanitizeRemoteUrl(remote_url)
    return {
        ...result,
        metadata: { ...result.metadata, git: sanitized === undefined ? git : { ...git, remote_url: sanitized } },
    }
}

function afterResponse(_context: Context, _params: unknown, result: unknown): unknown {
    if (isRecord(result) && Array.isArray(result.results)) {
        return { ...result, results: result.results.map(sanitizeRelease) }
    }
    return sanitizeRelease(result)
}

export default { afterResponse } satisfies ToolHooks<unknown>
