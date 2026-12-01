import { useActions, useValues } from 'kea'
import { useEffect, useMemo } from 'react'

import { LemonSkeleton } from '@posthog/lemon-ui'

import type { LLMSkillFileManifestApi } from 'products/skills/frontend/generated/api.schemas'
import { SkillFileContent } from 'products/skills/frontend/SkillFileContent'
import { skillFileLogic } from 'products/skills/frontend/skillFileLogic'
import { isMarkdownFile, splitBundledFrontmatter } from 'products/skills/frontend/skillFileRendering'

import { ScoutInstructionsDocument } from './ScoutInstructionsDocument'
import { headingsFromMarkdown } from './scoutInstructionsOutline'

/** A bundled file in the reader. Its content loads when it opens, one file at a time. */
export function ScoutInstructionsFile({
    skillName,
    teamId,
    version,
    file,
    files,
    onOpenFile,
}: {
    skillName: string
    teamId: number | undefined
    /** `undefined` reads the latest version. */
    version: number | undefined
    file: LLMSkillFileManifestApi
    files: LLMSkillFileManifestApi[]
    onOpenFile: (path: string | null) => void
}): JSX.Element {
    const logic = skillFileLogic({ skillName, filePath: file.path, version, teamId })
    const { content, contentLoading } = useValues(logic)
    const { autoOpen } = useActions(logic)

    useEffect(() => {
        autoOpen()
    }, [autoOpen])

    const isMarkdown = isMarkdownFile(file.path, file.content_type)
    const headings = useMemo(
        () => (isMarkdown && content !== null ? headingsFromMarkdown(splitBundledFrontmatter(content).body) : []),
        [isMarkdown, content]
    )

    return (
        <ScoutInstructionsDocument files={files} selectedPath={file.path} onOpenFile={onOpenFile} headings={headings}>
            {contentLoading || content === null ? (
                <div className="flex flex-col gap-2">
                    <LemonSkeleton className="h-3 w-full" />
                    <LemonSkeleton className="h-3 w-3/4" />
                    <LemonSkeleton className="h-3 w-1/2" />
                </div>
            ) : (
                <SkillFileContent file={file} content={content} />
            )}
        </ScoutInstructionsDocument>
    )
}
