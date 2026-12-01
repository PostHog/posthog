import { slugifyHeading } from 'lib/lemon-ui/LemonMarkdown'

import type { LLMSkillFileManifestApi, LLMSkillOutlineEntryApi } from 'products/skills/frontend/generated/api.schemas'
import { isMarkdownFile } from 'products/skills/frontend/skillFileRendering'

export interface InstructionsHeading {
    level: number
    /** The heading as a reader sees it, without markdown syntax. */
    label: string
    /** The id `LemonMarkdown` gives the rendered heading with `generateHeadingIds`. */
    slug: string
}

export type InstructionsFileKind = 'skill_md' | 'markdown' | 'code'

const FENCE_RE = /^(```|~~~)/
// An ATX heading. A closing run of `#` needs a space before it, so "C#" keeps its `#`.
const HEADING_RE = /^(#{1,6})\s+(.+?)(?:\s+#+)?\s*$/
const LINK_RE = /!?\[([^\]]*)\]\([^)]*\)/g

function toHeading(level: number, text: string): InstructionsHeading {
    // LemonMarkdown slugifies the rendered text, where a link shows only its label.
    const rendered = text.replace(LINK_RE, '$1')
    return { level, label: rendered.replace(/`|\*\*|__/g, ''), slug: slugifyHeading(rendered) }
}

export function headingsFromOutline(outline: readonly LLMSkillOutlineEntryApi[]): InstructionsHeading[] {
    return outline.map(({ level, text }) => toHeading(level, text))
}

/** A bundled markdown file's headings. A `#` line inside a fenced code block is code, so it is skipped. */
export function headingsFromMarkdown(markdown: string): InstructionsHeading[] {
    const headings: InstructionsHeading[] = []
    let inFence = false
    for (const rawLine of markdown.split('\n')) {
        const line = rawLine.trim()
        if (FENCE_RE.test(line)) {
            inFence = !inFence
            continue
        }
        const match = inFence ? null : HEADING_RE.exec(line)
        if (match) {
            headings.push(toHeading(match[1].length, match[2]))
        }
    }
    return headings
}

/** SKILL.md leads the Files list, so the bundled files that follow it are sorted by path. */
export function sortedSkillFiles(files: readonly LLMSkillFileManifestApi[]): LLMSkillFileManifestApi[] {
    return [...files].sort((a, b) => a.path.localeCompare(b.path))
}

export function instructionsFileKind(
    file: Pick<LLMSkillFileManifestApi, 'path' | 'content_type'> | null
): InstructionsFileKind {
    if (file === null) {
        return 'skill_md'
    }
    return isMarkdownFile(file.path, file.content_type) ? 'markdown' : 'code'
}
