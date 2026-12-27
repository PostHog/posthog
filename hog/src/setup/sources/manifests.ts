import { z } from 'zod'

import { parseJsonOrUndefined } from '@/core/json'

// Ported from the Wizard's project discovery, so a codebase gets the same matches from both. The
// parsers use regular expressions, so a malformed file gives fewer names instead of an error. A pattern
// that starts at `^` matches its indent with `[ \t]`, not `\s`, and a quoted name stops at the end of
// its line. Otherwise a file of blank lines or unclosed quotes is read again from every line.

const Dependencies = z.record(z.string(), z.unknown()).optional().catch(undefined)
const PackageJson = z.looseObject({ dependencies: Dependencies, devDependencies: Dependencies })
const ComposerJson = z.looseObject({ require: Dependencies, 'require-dev': Dependencies })

function withoutByteOrderMark(content: string): string {
    return content.charCodeAt(0) === 0xfeff ? content.slice(1) : content
}

function parsePackageJson(content: string): string[] | null {
    const manifest = parseJsonOrUndefined(withoutByteOrderMark(content), PackageJson)
    return manifest ? Object.keys({ ...manifest.dependencies, ...manifest.devDependencies }) : null
}

function parseComposerJson(content: string): string[] {
    const manifest = parseJsonOrUndefined(withoutByteOrderMark(content), ComposerJson)
    return Object.keys({ ...manifest?.require, ...manifest?.['require-dev'] })
        .filter((name) => name !== 'php' && !name.startsWith('ext-'))
        .map((name) => name.toLowerCase())
}

// PyPI compares names without case and treats `_` as `-`.
function normalizePyName(name: string): string {
    return name.toLowerCase().replace(/_/g, '-')
}

function requirementName(spec: string): string {
    return spec.replace(/\[[^\]]*\]/, '').split(/[<>=!~;\s]/)[0] ?? ''
}

function parseRequirementsTxt(content: string): string[] {
    return content
        .split('\n')
        .map((line) => line.trim())
        .filter((line) => line && !line.startsWith('#') && !line.startsWith('-'))
        .map(requirementName)
        .filter(Boolean)
        .map(normalizePyName)
}

// A bracket inside a string, such as an extra, doesn't close the array. An array that never closes
// gives no strings and ends at the end of the file.
function tomlArrayStrings(content: string, start: number): { strings: string[]; end: number } {
    const strings: string[] = []
    let i = start
    while (i < content.length) {
        const char = content[i]
        if (char === ']') {
            return { strings, end: i + 1 }
        }
        if (char === '#') {
            const lineEnd = content.indexOf('\n', i)
            if (lineEnd === -1) {
                break
            }
            i = lineEnd + 1
        } else if (char === '"' || char === "'") {
            const end = closingQuote(content, i)
            if (end === -1) {
                break
            }
            strings.push(content.slice(i + 1, end))
            i = end + 1
        } else {
            i += 1
        }
    }
    return { strings: [], end: content.length }
}

function closingQuote(content: string, open: number): number {
    const quote = content[open]
    for (let i = open + 1; i < content.length; i += 1) {
        if (content[i] === '\\' && quote === '"') {
            i += 1
        } else if (content[i] === quote) {
            return i
        }
    }
    return -1
}

function tomlSectionKeys(body: string, skip: readonly string[] = []): string[] {
    return body.split('\n').flatMap((line) => {
        const trimmed = line.trim()
        const equals = trimmed.indexOf('=')
        if (!trimmed || trimmed.startsWith('#') || equals <= 0) {
            return []
        }
        const name = trimmed.slice(0, equals).trim()
        return /^[a-zA-Z0-9._-]+$/.test(name) && !skip.includes(name.toLowerCase()) ? [normalizePyName(name)] : []
    })
}

// The search resumes after each array, and skips a commented-out marker, so a file of markers is read
// once instead of once per marker.
function parsePyprojectToml(content: string): string[] {
    const names: string[] = []
    const header = /dependencies\s*=\s*\[/g
    let read = 0
    for (let match = header.exec(content); match; match = header.exec(content)) {
        const before = content.slice(read, match.index)
        if (before.slice(before.lastIndexOf('\n') + 1).includes('#')) {
            const lineEnd = content.indexOf('\n', match.index)
            read = header.lastIndex = lineEnd === -1 ? content.length : lineEnd
            continue
        }
        const array = tomlArrayStrings(content, header.lastIndex)
        read = header.lastIndex = array.end
        for (const spec of array.strings) {
            const name = requirementName(spec)
            if (name) {
                names.push(normalizePyName(name))
            }
        }
    }
    const poetrySections =
        /\[tool\.poetry\.(?:dev-dependencies|dependencies|group\.[^.\]]+\.dependencies)\]([\s\S]*?)(?=\n\[|$)/g
    for (const section of content.matchAll(poetrySections)) {
        names.push(...tomlSectionKeys(section[1] ?? '', ['python']))
    }
    return names
}

function parsePipfile(content: string): string[] {
    return [...content.matchAll(/\[(packages|dev-packages)\]([\s\S]*?)(?=\n\[|$)/g)].flatMap((section) =>
        tomlSectionKeys(section[2] ?? '')
    )
}

function parseGemfile(content: string): string[] {
    return [...content.matchAll(/^[ \t]*gem[ \t]+['"]([^'"\n]+)['"]/gm)].map((match) => match[1] ?? '')
}

function parseCargoToml(content: string): string[] {
    const crates = new Map<string, string>()
    const add = (key: string, crate?: string): void => {
        if (crate !== undefined) {
            crates.set(key, crate)
        } else if (!crates.has(key)) {
            crates.set(key, key)
        }
    }
    let inDependencies = false
    let tableDependency: string | null = null
    for (const raw of content.split('\n')) {
        const line = raw.trim()
        // `[[bin]]` and other array tables end a dependency table too.
        const header = /^\[\[?([^\]]+)\]\]?\s*(?:#.*)?$/.exec(line)
        if (header) {
            const table = (header[1] ?? '').trim()
            tableDependency = /(?:^|\.)(?:dev-|build-)?dependencies\.([A-Za-z0-9_-]+)$/.exec(table)?.[1] ?? null
            if (tableDependency) {
                add(tableDependency)
            }
            inDependencies = /(?:^|\.)(?:dev-|build-)?dependencies$/.test(table)
            continue
        }
        if (tableDependency) {
            const renamed = /^package\s*=\s*"([^"]+)"/.exec(line)
            if (renamed) {
                add(tableDependency, renamed[1])
            }
            continue
        }
        if (!inDependencies) {
            continue
        }
        const entry = /^([A-Za-z0-9_-]+)(\.[A-Za-z0-9_-]+)?\s*=(.*)$/.exec(line)
        if (!entry) {
            continue
        }
        const [, key = '', subkey, value = ''] = entry
        const renamed =
            subkey === '.package'
                ? /^\s*"([^"]+)"/.exec(value)
                : subkey
                  ? null
                  : /\bpackage\s*=\s*"([^"]+)"/.exec(value)
        add(key, renamed?.[1])
    }
    return [...new Set(crates.values())]
}

function parsePodfile(content: string): string[] {
    return [...content.matchAll(/^[ \t]*pod[ \t]+['"]([^'"/\n]+)/gm)].map((match) => match[1] ?? '')
}

// `// indirect` requirements are left out, because a dependency of a dependency says little about the
// project. A final `/vN` is dropped, so `stripe-go/v82` matches the catalog's `stripe-go`.
function parseGoMod(content: string): string[] {
    const names: string[] = []
    const add = (line: string): void => {
        if (line && !line.startsWith('//') && !/\/\/\s*indirect\b/.test(line)) {
            names.push((line.split(/\s+/)[0] ?? '').replace(/\/v\d+$/, ''))
        }
    }
    let inBlock = false
    for (const raw of content.split('\n')) {
        const line = raw.trim()
        if (inBlock) {
            if (line.startsWith(')')) {
                inBlock = false
            } else {
                add(line)
            }
        } else if (/^require\s*\(\s*(?:\/\/.*)?$/.test(line)) {
            inBlock = true
        } else if (line.startsWith('require ')) {
            add(line.slice('require '.length).trim())
        }
    }
    return names
}

function parseMixExs(content: string): string[] {
    return [...content.matchAll(/\{\s*:([a-z][a-z0-9_]*)\s*,/g)].map((match) => match[1] ?? '')
}

const MAVEN_COORDINATE = /['"]([A-Za-z0-9_.-]+):([A-Za-z0-9_.-]+)(?::[^'"\s]*)?['"]/g
const GRADLE_MAP_NOTATION = /group\s*[:=]\s*['"]([^'"\n]+)['"]\s*,\s*name\s*[:=]\s*['"]([^'"\n]+)['"]/g

function coordinates(content: string, ...patterns: RegExp[]): string[] {
    return patterns.flatMap((pattern) => [...content.matchAll(pattern)].map((match) => `${match[1]}:${match[2]}`))
}

function parseGradleBuild(content: string): string[] {
    return coordinates(content, MAVEN_COORDINATE, GRADLE_MAP_NOTATION)
}

function parseGradleVersionCatalog(content: string): string[] {
    return coordinates(
        content,
        /\bmodule\s*=\s*"([^":\n]+):([^":\n]+)"/g,
        GRADLE_MAP_NOTATION,
        /^[ \t]*[A-Za-z0-9_.-]+[ \t]*=[ \t]*"([^":\s]+):([^":\s]+):[^"\n]*"/gm
    )
}

// Split on the opening tag rather than matched lazily, which would scan the rest of the file again
// for every unclosed `<dependency>`.
function parsePomXml(content: string): string[] {
    return content
        .split('<dependency>')
        .slice(1)
        .flatMap((piece) => {
            const close = piece.indexOf('</dependency>')
            const block = close === -1 ? undefined : piece.slice(0, close)
            const group = block && /<groupId>\s*([^<\s]+)\s*<\/groupId>/.exec(block)
            const artifact = block && /<artifactId>\s*([^<\s]+)\s*<\/artifactId>/.exec(block)
            return group && artifact ? [`${group[1]}:${artifact[1]}`] : []
        })
}

function parsePubspecYaml(content: string): string[] {
    const names: string[] = []
    let inDependencies = false
    let entryIndent: number | null = null
    for (const raw of content.split('\n')) {
        const trimmed = raw.trim()
        if (!trimmed || trimmed.startsWith('#')) {
            continue
        }
        const indent = raw.length - raw.trimStart().length
        if (indent === 0) {
            inDependencies = /^(dev_)?dependencies:\s*(?:#.*)?$/.test(trimmed)
            entryIndent = null
            continue
        }
        if (!inDependencies) {
            continue
        }
        entryIndent ??= indent
        const key = indent === entryIndent ? /^([A-Za-z0-9_]+)\s*:/.exec(trimmed) : null
        if (key?.[1]) {
            names.push(key[1])
        }
    }
    return names
}

// `host/owner/repo`, lowercased, without a scheme, a user, a port or `.git`, as the catalog lists
// Swift packages: `git@github.com:getsentry/sentry-cocoa.git` becomes `github.com/getsentry/sentry-cocoa`.
export function normalizeGitRemote(remote: string): string {
    let value = remote.trim().toLowerCase()
    const scheme = /^[a-z][a-z0-9+.-]*:\/\//.exec(value)
    value = scheme ? value.slice(scheme[0].length) : value.replace(/^([^/:]+):/, '$1/')
    const path = value.replace(/^[^@/]+@/, '').replace(/^([^/:]+):\d+\//, '$1/')
    // A loop, because `/\/+$/` retries from every slash of a long run that doesn't end the string.
    let end = path.length
    while (end > 0 && path[end - 1] === '/') {
        end -= 1
    }
    return path.slice(0, end).replace(/\.git$/, '')
}

function parsePackageSwift(content: string): string[] {
    return [...content.matchAll(/\burl\s*:\s*"([^"\n]+)"/g)].map((match) => normalizeGitRemote(match[1] ?? ''))
}

interface ManifestParser {
    ecosystem: string
    parse: (content: string) => string[] | null
}

// A map, so a file named `constructor` finds no parser.
export const MANIFEST_PARSERS: ReadonlyMap<string, ManifestParser> = new Map([
    ['package.json', { ecosystem: 'npm', parse: parsePackageJson }],
    ['requirements.txt', { ecosystem: 'pypi', parse: parseRequirementsTxt }],
    ['pyproject.toml', { ecosystem: 'pypi', parse: parsePyprojectToml }],
    ['Pipfile', { ecosystem: 'pypi', parse: parsePipfile }],
    ['Gemfile', { ecosystem: 'rubygems', parse: parseGemfile }],
    ['Cargo.toml', { ecosystem: 'cargo', parse: parseCargoToml }],
    ['Podfile', { ecosystem: 'cocoapods', parse: parsePodfile }],
    ['composer.json', { ecosystem: 'composer', parse: parseComposerJson }],
    ['go.mod', { ecosystem: 'go', parse: parseGoMod }],
    ['mix.exs', { ecosystem: 'hex', parse: parseMixExs }],
    ['build.gradle', { ecosystem: 'maven', parse: parseGradleBuild }],
    ['build.gradle.kts', { ecosystem: 'maven', parse: parseGradleBuild }],
    ['libs.versions.toml', { ecosystem: 'maven', parse: parseGradleVersionCatalog }],
    ['pom.xml', { ecosystem: 'maven', parse: parsePomXml }],
    ['pubspec.yaml', { ecosystem: 'pub', parse: parsePubspecYaml }],
    ['Package.swift', { ecosystem: 'swiftpm', parse: parsePackageSwift }],
])
