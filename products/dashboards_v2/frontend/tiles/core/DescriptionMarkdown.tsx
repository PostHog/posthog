import './DescriptionMarkdown.css'

import { fromMarkdown } from 'mdast-util-from-markdown'
import type { ReactNode } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import remarkGfm from 'remark-gfm'

type MarkdownNode = { type: string; value?: string; alt?: string | null; children?: MarkdownNode[] }

const BLOCK_PARENTS = new Set(['root', 'list', 'listItem', 'blockquote'])

function plainText(node: MarkdownNode): string {
    if (node.type === 'html') {
        return ''
    }
    if (node.type === 'image') {
        return node.alt ?? ''
    }
    if (node.type === 'break') {
        return ' '
    }
    return node.value ?? node.children?.map(plainText).join(BLOCK_PARENTS.has(node.type) ? '\n' : '') ?? ''
}

/** A description as plain text, for a hover title or an accessible name, which would show Markdown syntax as typed. */
export function descriptionText(text: string): string {
    return plainText(fromMarkdown(text) as MarkdownNode)
}

function LowKeyHeading({ children }: { children?: ReactNode }): JSX.Element {
    return (
        <p>
            <strong>{children}</strong>
        </p>
    )
}

// Headings show as bold text so a description never outranks its title. An image shows as its alt text, so a viewer
// never loads an image from a URL an editor typed.
const COMPONENTS: Components = {
    h1: LowKeyHeading,
    h2: LowKeyHeading,
    h3: LowKeyHeading,
    h4: LowKeyHeading,
    h5: LowKeyHeading,
    h6: LowKeyHeading,
    img: ({ alt }) => <span>{alt}</span>,
}

// A link can't sit inside a button, so a description drawn in one shows link text only.
const COMPONENTS_WITHOUT_LINKS: Components = { ...COMPONENTS, a: ({ children }) => <span>{children}</span> }

export function DescriptionMarkdown({ text, disableLinks }: { text: string; disableLinks?: boolean }): JSX.Element {
    return (
        <div className="dash-DescriptionMarkdown">
            {/* oxlint-disable-next-line react/forbid-elements -- Dashboards v2 can't import LemonMarkdown, which wraps this. */}
            <ReactMarkdown
                remarkPlugins={[remarkGfm]}
                components={disableLinks ? COMPONENTS_WITHOUT_LINKS : COMPONENTS}
            >
                {text}
            </ReactMarkdown>
        </div>
    )
}
