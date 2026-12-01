export type SourceFileHost = 'github' | 'gitlab' | 'other'

export interface SourceFile {
    url: string
    host: SourceFileHost
    repo: string
    path: string
}

const GITHUB_FILE = /^\/([^/]+\/[^/]+)\/blob\/([^/]+)\/(.+)$/
const GITLAB_FILE = /^\/(.+?)\/-\/blob\/([^/]+)\/(.+)$/

export function parseSourceFile(url: string): SourceFile {
    const parsed = safeUrl(url)
    const host = parsed?.hostname.replace(/^www\./, '')
    const match =
        host === 'github.com'
            ? parsed?.pathname.match(GITHUB_FILE)
            : host === 'gitlab.com'
              ? parsed?.pathname.match(GITLAB_FILE)
              : null
    if (parsed && match) {
        return {
            url,
            host: host === 'github.com' ? 'github' : 'gitlab',
            repo: match[1],
            path: safeDecode(match[3]),
        }
    }
    const path = parsed ? `${parsed.hostname}${parsed.pathname}`.replace(/\/$/, '') : url
    return { url, host: 'other', repo: '', path }
}

export function repoUrl(file: SourceFile): string | null {
    return file.host === 'other' ? null : `https://${file.host}.com/${file.repo}`
}

function safeDecode(text: string): string {
    try {
        return decodeURIComponent(text)
    } catch {
        return text
    }
}

function safeUrl(url: string): URL | null {
    try {
        return new URL(url)
    } catch {
        return null
    }
}
