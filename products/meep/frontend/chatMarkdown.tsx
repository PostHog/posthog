import { useMemo } from 'react'

import type { LemonMarkdownComponents } from 'lib/lemon-ui/LemonMarkdown'
import { Link } from 'lib/lemon-ui/Link'

import { hogUrl } from './hogSections'
import type { HogFileEntry } from './useHogFiles'

export function chatFileLink(href: string, hog: string, files?: HogFileEntry[]): string | null {
    if (!href || href.startsWith('#')) {
        return null
    }
    if (!/^(?:[a-z][a-z0-9+.-]*:|\/)/i.test(href)) {
        const path = href.replace(/^\.\//, '')
        const entry = files?.find((file) => file.path === path) ?? files?.find((file) => file.path.endsWith('/' + path))
        return hogUrl(hog, 'files', entry?.path ?? path)
    }
    const url = new URL(href, window.location.origin)
    if (url.origin !== window.location.origin) {
        return null
    }
    const artifact = /^\/api\/projects\/\d+\/tasks\/[^/]+\/runs\/[^/]+\/artifacts\/([^/]+)\/download\/?$/.exec(
        url.pathname
    )
    if (!artifact) {
        return null
    }
    return hogUrl(hog, 'files', files?.find((entry) => entry.artifact?.id === artifact[1])?.path)
}

export function useChatMarkdown(hog: string, files?: HogFileEntry[]): LemonMarkdownComponents {
    return useMemo(
        () => ({
            a: ({ href, children }) => {
                if (!href) {
                    return <>{children}</>
                }
                let dest: string | null
                try {
                    dest = chatFileLink(href, hog, files)
                } catch {
                    dest = null
                }
                return dest ? (
                    <Link to={dest}>{children}</Link>
                ) : (
                    <Link to={href} target="_blank" targetBlankIcon>
                        {children}
                    </Link>
                )
            },
        }),
        [hog, files]
    )
}

export function ChatUserText({ text, hog }: { text: string; hog: string }): JSX.Element {
    return (
        <div className="whitespace-pre-wrap break-words">
            {text.split('\n').map((line, index) => (
                <span key={index}>
                    {index > 0 && '\n'}
                    {line.startsWith('File · ') ? (
                        <Link to={hogUrl(hog, 'files', line.slice('File · '.length))}>{line}</Link>
                    ) : (
                        line
                    )}
                </span>
            ))}
        </div>
    )
}
