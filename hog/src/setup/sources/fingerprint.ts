import { createHash } from 'node:crypto'
import { dirname, isAbsolute, join, relative, resolve, sep } from 'node:path'

import type { Runtime } from '@/core/runtime'

import { normalizeGitRemote } from './manifests'

// A port of the Wizard's `workspaceFingerprint`, which must give the same hash for the same folder,
// so a Wizard run and a hog setup run in one codebase update one scan record.

const MAX_PARENT_DIRS = 64
// Git's own files are small. Anything larger at these paths is not one.
const MAX_GIT_FILE_BYTES = 64 * 1024

interface Repository {
    remote: string
    root: string
}

// The project controls these paths, and a FIFO or a device there would block the read.
async function readGitFile(runtime: Runtime, file: string): Promise<string | null> {
    const size = await runtime.fileSize(file)
    if (size === undefined || size > MAX_GIT_FILE_BYTES) {
        return null
    }
    return runtime.readFile(file).catch(() => null)
}

async function realPathWithin(runtime: Runtime, target: string, realRoot: string): Promise<string | null> {
    try {
        if (!(await runtime.exists(target))) {
            return null
        }
        const real = await runtime.realPath(target)
        const fromRoot = relative(realRoot, real)
        return fromRoot === '' || (!fromRoot.startsWith('..') && !isAbsolute(fromRoot)) ? real : null
    } catch {
        return null
    }
}

// A `.git` file or a worktree's `commondir` is followed only to a place inside the scanned folder,
// because the project chooses what they say. Otherwise there is no repository to read.
async function findGitConfigDir(runtime: Runtime, folder: string): Promise<{ root: string; gitDir: string } | null> {
    let realFolder: string
    try {
        if (!(await runtime.exists(folder))) {
            return null
        }
        realFolder = await runtime.realPath(folder)
    } catch {
        return null
    }
    let dir = resolve(folder)
    for (let depth = 0; depth < MAX_PARENT_DIRS; depth += 1) {
        const dotGit = join(dir, '.git')
        let gitDir: string | null = null
        if (await runtime.isDirectory(dotGit)) {
            gitDir = dotGit
        } else {
            const pointer = /^gitdir:\s*(.+)$/m.exec((await readGitFile(runtime, dotGit)) ?? '')
            if (pointer) {
                gitDir = await realPathWithin(runtime, resolve(dir, (pointer[1] ?? '').trim()), realFolder)
                if (!gitDir) {
                    return null
                }
            }
        }
        if (gitDir) {
            const common = (await readGitFile(runtime, join(gitDir, 'commondir')))?.trim()
            if (!common) {
                return { root: dir, gitDir }
            }
            const commonDir = await realPathWithin(runtime, resolve(gitDir, common), realFolder)
            return commonDir ? { root: dir, gitDir: commonDir } : null
        }
        const parent = dirname(dir)
        if (parent === dir) {
            return null
        }
        dir = parent
    }
    return null
}

async function readRepository(runtime: Runtime, folder: string): Promise<Repository | null> {
    const found = await findGitConfigDir(runtime, folder)
    if (!found) {
        return null
    }
    const config = await readGitFile(runtime, join(found.gitDir, 'config'))
    if (!config) {
        return null
    }
    let inOrigin = false
    for (const raw of config.split('\n')) {
        const line = raw.trim()
        const section = /^\[([^\]]+)\]$/.exec(line)
        if (section) {
            inOrigin = /^remote\s+"origin"$/.test((section[1] ?? '').trim())
            continue
        }
        if (!inOrigin) {
            continue
        }
        const remote = /^url\s*=\s*(.+)$/.exec(line)?.[1]?.trim()
        if (remote) {
            return { remote, root: found.root }
        }
    }
    return null
}

// Salted with the project ID, so the hash can't be matched to a public repository across projects.
export async function workspaceFingerprint(
    runtime: Runtime,
    projectId: number | string,
    folder: string
): Promise<string> {
    const absolute = resolve(folder)
    const repository = await readRepository(runtime, absolute)
    const fromRoot = repository ? relative(repository.root, absolute) : ''
    const workspace = repository
        ? `${normalizeGitRemote(repository.remote)}:${fromRoot ? fromRoot.split(sep).join('/') : '.'}`
        : absolute
    return createHash('sha256').update(`${projectId}:${workspace}`).digest('hex')
}
