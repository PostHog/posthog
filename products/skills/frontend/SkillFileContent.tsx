import { CodeSnippet } from 'lib/components/CodeSnippet/CodeSnippet'
import { LemonMarkdownWithMermaid } from 'lib/lemon-ui/LemonMarkdown/LemonMarkdownWithMermaid'

import type { LLMSkillFileManifestApi } from 'products/skills/frontend/generated/api.schemas'

import { getFileLanguage, isMarkdownFile, splitBundledFrontmatter } from './skillFileRendering'

/** One bundled file's loaded content, read-only. The skill scene and the scout page both render files with it. */
export function SkillFileContent({
    file,
    content,
}: {
    file: Pick<LLMSkillFileManifestApi, 'path' | 'content_type'>
    content: string
}): JSX.Element {
    if (isMarkdownFile(file.path, file.content_type)) {
        return <BundledMarkdown content={content} />
    }
    const codeLanguage = getFileLanguage(file.path, file.content_type)
    if (codeLanguage !== null) {
        return (
            <CodeSnippet language={codeLanguage} compact thing={file.path} maxLinesWithoutExpansion={20}>
                {content}
            </CodeSnippet>
        )
    }
    return <pre className="max-h-80 overflow-auto text-xs whitespace-pre-wrap">{content}</pre>
}

function BundledMarkdown({ content }: { content: string }): JSX.Element {
    const { frontmatter, body } = splitBundledFrontmatter(content)
    return (
        <>
            {frontmatter && (
                <pre className="mb-2 overflow-auto whitespace-pre-wrap rounded bg-fill-secondary px-2 py-1 font-mono text-xs text-muted">
                    {frontmatter}
                </pre>
            )}
            <LemonMarkdownWithMermaid className="text-sm" generateHeadingIds>
                {body}
            </LemonMarkdownWithMermaid>
        </>
    )
}
