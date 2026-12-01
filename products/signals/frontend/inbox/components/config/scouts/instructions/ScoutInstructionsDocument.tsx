import { useMemo, useRef } from 'react'

import type { LLMSkillFileManifestApi } from 'products/skills/frontend/generated/api.schemas'

import { ScoutInstructionsNarrowNav } from './ScoutInstructionsNarrowNav'
import { InstructionsHeading } from './scoutInstructionsOutline'
import { ScoutInstructionsRail } from './ScoutInstructionsRail'
import { useActiveHeadingSlug } from './useActiveHeadingSlug'

/** One file of the skill in the reader, with the rail that navigates it. The rail sits above the reader in a narrow pane. */
export function ScoutInstructionsDocument({
    files,
    selectedPath,
    onOpenFile,
    headings,
    children,
}: {
    files: LLMSkillFileManifestApi[]
    selectedPath: string | null
    onOpenFile: (path: string | null) => void
    headings: InstructionsHeading[]
    children: React.ReactNode
}): JSX.Element {
    const readerRef = useRef<HTMLDivElement | null>(null)
    const slugs = useMemo(() => headings.map((heading) => heading.slug), [headings])
    const activeSlug = useActiveHeadingSlug(readerRef, slugs)

    const scrollToHeading = (slug: string): void => {
        readerRef.current?.querySelector(`#${CSS.escape(slug)}`)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
    }

    const navProps = { files, selectedPath, onOpenFile, headings, onSelectHeading: scrollToHeading }

    return (
        <div className="flex flex-col gap-3 @3xl:flex-row @3xl:items-start">
            <ScoutInstructionsRail {...navProps} activeSlug={activeSlug} className="hidden @3xl:flex" />
            <ScoutInstructionsNarrowNav {...navProps} className="@3xl:hidden" />
            <div
                ref={readerRef}
                className="min-w-0 flex-1 rounded border bg-bg-light p-3"
                data-attr="scout-instructions-reader"
            >
                {children}
            </div>
        </div>
    )
}
