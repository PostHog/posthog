import { Fragment, type ReactNode, useMemo } from 'react'

import { CodeSnippet, getLanguage, Language } from 'lib/components/CodeSnippet'
import type { LemonMarkdownComponents } from 'lib/lemon-ui/LemonMarkdown'
import { Link } from 'lib/lemon-ui/Link'

import type { HogFileEntry } from './hogFilesLogic'
import { hogUrl } from './hogSections'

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

export const SNAKE_CODE = /`[^`\n]*\w_\w[^`\n]*`/

function breakable(children: ReactNode): ReactNode {
    if (typeof children !== 'string' || !children.includes('_')) {
        return children
    }
    return children.split(/(?<=_)/).map((part, index) => (
        <Fragment key={index}>
            {index > 0 && <wbr />}
            {part}
        </Fragment>
    ))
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
            code: ({ className, children, node }) => {
                const language = /language-(\w+)/.exec(className || '')
                if (language || node?.position?.start.line !== node?.position?.end.line) {
                    return (
                        <CodeSnippet language={language ? getLanguage(language[1]) : Language.Text} compact>
                            {String(children).replace(/\n$/, '')}
                        </CodeSnippet>
                    )
                }
                return <code className={className}>{breakable(children)}</code>
            },
        }),
        [hog, files]
    )
}

export function splitUserText(text: string): { body: string; attachments: string[] } {
    const lines = text.split('\n')
    return {
        body: lines
            .filter((line) => !line.startsWith('File · '))
            .join('\n')
            .trim(),
        attachments: lines.filter((line) => line.startsWith('File · ')).map((line) => line.slice('File · '.length)),
    }
}

export function ChatUserText({ text }: { text: string }): JSX.Element {
    return <div className="whitespace-pre-wrap break-words">{splitUserText(text).body}</div>
}
