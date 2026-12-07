import { join } from 'node:path'

import type { Runtime } from '@/core/runtime'

import { MANIFEST_PARSERS } from './manifests'

// Ported from the Wizard's project discovery. It keeps package names, `.env*` key NAMES and script
// hosts, and never a `.env` value or any other file content.

// Dependency folders, build output and virtual environments, which hold other projects' manifests.
const IGNORED_FOLDERS = new Set([
    'node_modules',
    '.git',
    '.next',
    '.nuxt',
    '.svelte-kit',
    '.turbo',
    '.cache',
    '.parcel-cache',
    'dist',
    'build',
    'out',
    'coverage',
    '.coverage',
    'venv',
    '.venv',
    '__pycache__',
    '.pytest_cache',
    'vendor',
    'target',
    '.gradle',
    '.idea',
    '.vscode',
    'site-packages',
    'DerivedData',
    'Pods',
])

// Deep enough for `apps/<name>/.env.local` in a monorepo, shallow enough to stay quick in a large one.
const MAX_DEPTH = 3
const MAX_FOLDER_ENTRIES = 10_000
const MAX_FILES = 100_000
const MAX_FILE_CHARS = 2 * 1024 * 1024
const MAX_ENV_KEYS = 5_000
const MAX_FILES_PER_NAME = 20

// Only templates with a `<script` tag count against MAX_SCRIPT_TEMPLATES.
const MAX_TEMPLATES = 4_000
const MAX_SCRIPT_TEMPLATES = 300
const MAX_TEMPLATE_CHARS = 512 * 1024
const TEMPLATE_SUFFIXES = [
    '.html',
    '.htm',
    '.erb',
    '.ejs',
    '.hbs',
    '.jinja',
    '.j2',
    '.twig',
    '.blade.php',
    '.heex',
    '.liquid',
    '.vue',
    '.svelte',
    '.astro',
    '.jsx',
    '.tsx',
]

interface Manifest {
    path: string
    ecosystem: string
    packages: string[]
}

export interface FolderScan {
    manifests: Manifest[]
    envKeys: Map<string, string[]>
    scriptHosts: Map<string, string[]>
    // False when the walk stopped at a limit or skipped a folder or file it couldn't read, so PostHog
    // keeps the tools an earlier scan found instead of removing the ones this scan didn't see.
    complete: boolean
}

// Characters a folder name can carry into an agent's prompt or a terminal: controls, line and
// paragraph separators, the bidi and zero-width characters that hide text, and the backtick that
// would close the code span a path is shown in.
// eslint-disable-next-line no-control-regex
const UNSAFE_PATH_CHARS =
    /[\u0000-\u001F\u007F-\u009F\u061C\u200B-\u200F\u2028\u2029\u202A-\u202E\u2066-\u2069\uFEFF`]/g
const MAX_PATH_CHARS = 120

// A repository names its own folders, so a path is cleaned before it reaches an agent. A path with
// nothing readable left names `.env`, so the signal still points somewhere to look.
export function reportedPath(path: string): string {
    const flattened = path.replace(UNSAFE_PATH_CHARS, '?')
    const capped = flattened.length > MAX_PATH_CHARS ? `${flattened.slice(0, MAX_PATH_CHARS)}\u2026` : flattened
    return /^[\s/?]*$/.test(capped) ? '.env' : capped
}

// The key names of a dotenv file. A quoted value can run over several lines, as a private key does,
// and none of those lines counts as a key, so no part of a value is ever returned. A value is skipped
// also under a key that isn't reported, such as `APP.CONFIG`.
export function parseEnvKeyNames(content: string): string[] {
    const keys: string[] = []
    const lines = content.split('\n')
    const absent = new Set<string>()
    for (let i = 0; i < lines.length; i += 1) {
        const trimmed = (lines[i] ?? '').trim()
        const match = /^(?:export\s+)?([^\s=#][^\s=]*)\s*=\s*(.*)$/.exec(trimmed)
        if (!match?.[1]) {
            continue
        }
        if (/^[A-Za-z_][A-Za-z0-9_]*$/.test(match[1])) {
            keys.push(match[1])
        }
        const value = match[2] ?? ''
        const quote = value[0]
        if (quote === undefined || !'"\'`'.includes(quote)) {
            continue
        }
        if (closingQuoteIndex(value, quote, 1) !== -1 || absent.has(quote)) {
            continue
        }
        // The value runs to the line that closes its quote. With no such line it is one line, as dotenv reads it.
        let end = -1
        for (let j = i + 1; j < lines.length && end === -1; j += 1) {
            if (closingQuoteIndex(lines[j] ?? '', quote, 0) !== -1) {
                end = j
            }
        }
        if (end === -1) {
            absent.add(quote)
        } else {
            i = end
        }
    }
    return keys
}

function closingQuoteIndex(text: string, quote: string, from: number): number {
    for (let i = text.indexOf(quote, from); i !== -1; i = text.indexOf(quote, i + 1)) {
        let backslashes = 0
        for (let k = i - 1; k >= 0 && text[k] === '\\'; k -= 1) {
            backslashes += 1
        }
        if (quote !== '"' || backslashes % 2 === 0) {
            return i
        }
    }
    return -1
}

const SCRIPT_OPEN = '<script'
const SCRIPT_OPEN_LENGTH = SCRIPT_OPEN.length

const URL_HOST = /(?:https?:)?\/\/([a-z0-9-]+(?:\.[a-z0-9-]+)+)/gi

// Case-insensitive, so a Next.js `<Script>` counts. A plain scan with `indexOf`, so a template full of
// unclosed tags stays linear.
function scriptElements(content: string): string[] {
    const lower = content.toLowerCase()
    const elements: string[] = []
    let from = 0
    for (;;) {
        const start = lower.indexOf(SCRIPT_OPEN, from)
        if (start === -1) {
            return elements
        }
        const after = lower.charAt(start + SCRIPT_OPEN_LENGTH)
        if (after !== '' && !/[\s>/]/.test(after)) {
            from = start + 1
            continue
        }
        const tagEnd = endOfTag(content, start)
        let end = tagEnd
        if (content.charAt(tagEnd - 1) !== '/') {
            const close = lower.indexOf('</script', tagEnd)
            end = close === -1 ? content.length : close
        }
        elements.push(content.slice(start, end))
        if (end >= content.length) {
            return elements
        }
        from = end + 1
    }
}

// The `>` that closes the tag opened at `start`. A `>` inside a quoted value or a JSX `{...}`, such as
// the arrow function in `<Script onLoad={() => ...}>`, doesn't close it.
function endOfTag(content: string, start: number): number {
    let quote: string | null = null
    let braces = 0
    for (let i = start; i < content.length; i += 1) {
        const char = content[i]
        if (quote) {
            if (char === quote) {
                quote = null
            }
        } else if (char === '"' || char === "'" || char === '`') {
            quote = char
        } else if (char === '{') {
            braces += 1
        } else if (char === '}') {
            braces = Math.max(0, braces - 1)
        } else if (char === '>' && braces === 0) {
            return i
        }
    }
    return content.length
}

// The catalog hosts a template's `<script>` elements load from, including subdomains. A host is kept
// as the catalog names it, so a customer subdomain such as `acme.zendesk.com` never leaves the machine.
export function catalogHostsIn(content: string, catalogHosts: readonly string[]): string[] {
    const found = new Set<string>()
    for (const element of scriptElements(content)) {
        for (const match of element.matchAll(URL_HOST)) {
            const host = (match[1] ?? '').toLowerCase()
            for (const catalogHost of catalogHosts) {
                if (host === catalogHost || host.endsWith(`.${catalogHost}`)) {
                    found.add(catalogHost)
                }
            }
        }
    }
    return [...found]
}

function addFile(map: Map<string, string[]>, name: string, file: string, maxNames = Infinity): boolean {
    const files = map.get(name)
    if (files) {
        if (files.length < MAX_FILES_PER_NAME && !files.includes(file)) {
            files.push(file)
        }
    } else if (map.size < maxNames) {
        map.set(name, [file])
    } else {
        return false
    }
    return true
}

// A UTF-8 character takes at most 3 bytes per UTF-16 unit, so a larger file is over the cap without
// reading it. A FIFO or a device has no size, and reading one could block.
async function readCapped(runtime: Runtime, path: string, maxChars: number): Promise<string | undefined> {
    const size = await runtime.fileSize(path)
    if (size === undefined || size > maxChars * 3) {
        return undefined
    }
    const content = await runtime.readFile(path).catch(() => undefined)
    return content !== undefined && content.length <= maxChars ? content : undefined
}

// Walks `root` and the folders under it, up to MAX_DEPTH levels down. Symbolic links are not followed,
// because one can point outside the project. Never throws: a folder it can't read counts as empty.
export async function scanFolder(runtime: Runtime, root: string, catalogHosts: readonly string[]): Promise<FolderScan> {
    const scan: FolderScan = { manifests: [], envKeys: new Map(), scriptHosts: new Map(), complete: true }
    const templates: { path: string; file: string }[] = []
    const stack = [{ folder: root, relative: '', depth: 0 }]
    let filesSeen = 0

    while (stack.length > 0) {
        if (filesSeen >= MAX_FILES) {
            scan.complete = false
            break
        }
        const { folder, relative, depth } = stack.pop()!
        const listed = await runtime.listEntries(folder).catch(() => undefined)
        if (!listed) {
            scan.complete = false
            continue
        }
        const { files, folders } = listed
        const below = (name: string): string => (relative ? `${relative}/${name}` : name)
        if (files.length + folders.length > MAX_FOLDER_ENTRIES) {
            scan.complete = false
        }

        for (const name of files.slice(0, MAX_FOLDER_ENTRIES)) {
            if (filesSeen >= MAX_FILES) {
                break
            }
            filesSeen += 1
            const path = join(folder, name)
            const file = reportedPath(below(name))
            const parser = MANIFEST_PARSERS.get(name)

            if (name.startsWith('.env')) {
                const content = await readCapped(runtime, path, MAX_FILE_CHARS)
                if (content === undefined) {
                    scan.complete = false
                }
                for (const key of parseEnvKeyNames(content ?? '')) {
                    if (!addFile(scan.envKeys, key, file, MAX_ENV_KEYS)) {
                        scan.complete = false
                    }
                }
            } else if (parser) {
                const content = await readCapped(runtime, path, MAX_FILE_CHARS)
                if (content === undefined) {
                    scan.complete = false
                }
                const packages = content === undefined ? null : parser.parse(content)
                if (packages) {
                    scan.manifests.push({ path: file, ecosystem: parser.ecosystem, packages: [...new Set(packages)] })
                }
            } else if (catalogHosts.length > 0 && TEMPLATE_SUFFIXES.some((suffix) => name.endsWith(suffix))) {
                if (templates.length < MAX_TEMPLATES) {
                    templates.push({ path, file })
                } else {
                    scan.complete = false
                }
            }
        }

        if (depth < MAX_DEPTH) {
            const children = folders
                .slice(0, Math.max(0, MAX_FOLDER_ENTRIES - files.length))
                .filter((name) => !name.startsWith('.') && !IGNORED_FOLDERS.has(name))
                .reverse()
            for (const name of children) {
                stack.push({
                    folder: join(folder, name),
                    relative: below(name),
                    depth: depth + 1,
                })
            }
        }
    }

    let scriptTemplates = 0
    for (const template of templates) {
        if (scriptTemplates >= MAX_SCRIPT_TEMPLATES) {
            scan.complete = false
            break
        }
        const content = await readCapped(runtime, template.path, MAX_TEMPLATE_CHARS)
        if (content === undefined) {
            scan.complete = false
            continue
        }
        if (!/<script\b/i.test(content)) {
            continue
        }
        scriptTemplates += 1
        for (const host of catalogHostsIn(content, catalogHosts)) {
            addFile(scan.scriptHosts, host, template.file)
        }
    }

    return scan
}
