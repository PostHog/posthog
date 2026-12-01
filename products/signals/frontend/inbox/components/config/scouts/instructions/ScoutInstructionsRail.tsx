import clsx from 'clsx'

import { IconDocument } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import type { LLMSkillFileManifestApi } from 'products/skills/frontend/generated/api.schemas'

import { InstructionsHeading } from './scoutInstructionsOutline'

const INDENT_BY_DEPTH = ['', 'pl-3', 'pl-6', 'pl-9']

/** The wide-pane rail beside the reader: the selected file's headings, then every file of the skill. */
export function ScoutInstructionsRail({
    files,
    selectedPath,
    onOpenFile,
    headings,
    activeSlug,
    onSelectHeading,
    className,
}: {
    files: LLMSkillFileManifestApi[]
    selectedPath: string | null
    onOpenFile: (path: string | null) => void
    headings: InstructionsHeading[]
    activeSlug: string | null
    onSelectHeading: (slug: string) => void
    className?: string
}): JSX.Element {
    const topLevel = Math.min(...headings.map((heading) => heading.level))

    return (
        <nav
            aria-label="Instructions"
            // Sticky inside the scout page's scroll pane, so the rail stays beside a long file.
            className={clsx('sticky top-0 max-h-screen w-56 shrink-0 flex-col gap-4 overflow-y-auto', className)}
        >
            <section className="flex flex-col gap-1">
                <h4
                    className={clsx(
                        'm-0 text-xs font-semibold uppercase',
                        headings.length ? 'text-secondary' : 'text-muted'
                    )}
                >
                    Contents
                </h4>
                {headings.length === 0 ? (
                    <span className="text-xs text-muted">No headings in this file.</span>
                ) : (
                    <ul className="m-0 flex list-none flex-col p-0">
                        {headings.map((heading, index) => (
                            <li
                                key={`${index}-${heading.slug}`}
                                className={
                                    INDENT_BY_DEPTH[Math.min(heading.level - topLevel, INDENT_BY_DEPTH.length - 1)]
                                }
                            >
                                <LemonButton
                                    size="xsmall"
                                    fullWidth
                                    truncate
                                    active={heading.slug === activeSlug}
                                    onClick={() => onSelectHeading(heading.slug)}
                                    tooltip={heading.label}
                                    data-attr="scout-instructions-heading"
                                >
                                    {heading.label}
                                </LemonButton>
                            </li>
                        ))}
                    </ul>
                )}
            </section>
            <section className="flex flex-col gap-1">
                <h4 className="m-0 text-xs font-semibold uppercase text-secondary">Files</h4>
                <ul className="m-0 flex list-none flex-col p-0">
                    {[null, ...files.map((file) => file.path)].map((path) => (
                        <li key={path ?? 'SKILL.md'}>
                            <LemonButton
                                size="small"
                                fullWidth
                                truncate
                                icon={<IconDocument />}
                                active={path === selectedPath}
                                onClick={() => onOpenFile(path)}
                                tooltip={path ?? undefined}
                                data-attr="scout-instructions-file"
                            >
                                <span className="font-mono text-xs">{path ?? 'SKILL.md'}</span>
                            </LemonButton>
                        </li>
                    ))}
                </ul>
            </section>
        </nav>
    )
}
