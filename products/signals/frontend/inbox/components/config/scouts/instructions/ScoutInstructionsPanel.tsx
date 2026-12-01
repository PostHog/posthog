import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { LemonBanner, LemonButton, LemonSkeleton } from '@posthog/lemon-ui'

import { LemonMarkdownWithMermaid } from 'lib/lemon-ui/LemonMarkdown/LemonMarkdownWithMermaid'
import { teamLogic } from 'scenes/teamLogic'

import type { SignalScoutConfigApi as SignalScoutConfig } from 'products/signals/frontend/generated/api.schemas'
import { isSkill, llmSkillLogic } from 'products/skills/frontend/llmSkillLogic'

import { captureScoutAction } from '../../../../inboxAnalytics'
import { inboxSceneLogic } from '../../../../inboxSceneLogic'
import { ScoutInstructionsDocument } from './ScoutInstructionsDocument'
import { ScoutInstructionsFile } from './ScoutInstructionsFile'
import { headingsFromOutline, instructionsFileKind, sortedSkillFiles } from './scoutInstructionsOutline'
import { ScoutInstructionsVersionLine } from './ScoutInstructionsVersionLine'

/**
 * The Instructions tab: a read-only reader for the skill the scout runs on, so a person can check why
 * it reported something without leaving the scout. The skill store stays the place to edit it.
 */
export function ScoutInstructionsPanel({ config }: { config: SignalScoutConfig }): JSX.Element {
    const { currentProjectId } = useValues(teamLogic)
    const { scoutInstructionsFile, scoutInstructionsVersion } = useValues(inboxSceneLogic)
    const { setScoutInstructionsFile, setScoutInstructionsVersion } = useActions(inboxSceneLogic)
    // A scout's skill is seeded on the canonical parent team, so read it there rather than in the child
    // environment the page may be scoped to.
    const teamId = typeof currentProjectId === 'number' ? currentProjectId : undefined
    const logic = llmSkillLogic({ skillName: config.skill_name, selectedVersion: scoutInstructionsVersion, teamId })
    const { skill, versions, shouldDisplaySkeleton, isSkillAccessDenied, hasSkillLoadError, skillLoading } =
        useValues(logic)
    const { loadSkill } = useActions(logic)

    const resolvedSkill = isSkill(skill) ? skill : null
    const files = useMemo(() => (resolvedSkill ? sortedSkillFiles(resolvedSkill.files) : []), [resolvedSkill])
    const skillMdHeadings = useMemo(
        () => (resolvedSkill ? headingsFromOutline(resolvedSkill.outline) : []),
        [resolvedSkill]
    )

    if (shouldDisplaySkeleton) {
        return (
            <div className="flex flex-col gap-3">
                <LemonSkeleton className="h-8 w-full rounded" />
                <LemonSkeleton className="h-64 w-full rounded" />
            </div>
        )
    }

    if (isSkillAccessDenied) {
        return (
            <LemonBanner type="info">
                You don't have access to this scout's skill. Ask a project admin for access to skills to read its
                instructions.
            </LemonBanner>
        )
    }

    if (hasSkillLoadError) {
        return (
            <div className="flex items-center gap-3 rounded border border-danger bg-danger-highlight px-4 py-3.5">
                <span className="flex-1 text-xs text-danger">Couldn't load this scout's instructions.</span>
                <LemonButton
                    type="secondary"
                    size="small"
                    status="danger"
                    loading={skillLoading}
                    onClick={() => loadSkill()}
                >
                    Retry
                </LemonButton>
            </div>
        )
    }

    if (!resolvedSkill) {
        return (
            <div className="rounded border border-dashed border-primary bg-surface-primary px-4 py-6 text-center text-sm text-muted">
                This scout's skill wasn't found in the skill store.
            </div>
        )
    }

    const selectedFile = scoutInstructionsFile
        ? (files.find((file) => file.path === scoutInstructionsFile) ?? null)
        : null

    const openFile = (path: string | null): void => {
        if (path === scoutInstructionsFile) {
            return
        }
        captureScoutAction({
            actionType: 'open_instructions_file',
            surface: 'scout_detail',
            skillName: config.skill_name,
            extra: { file_kind: instructionsFileKind(files.find((file) => file.path === path) ?? null) },
        })
        setScoutInstructionsFile(path)
    }

    const selectVersion = (version: number | null): void => {
        captureScoutAction({
            actionType: 'switch_instructions_version',
            surface: 'scout_detail',
            skillName: config.skill_name,
            extra: { is_latest: version === null },
        })
        setScoutInstructionsVersion(version)
    }

    return (
        <div className="@container flex flex-col gap-3">
            <ScoutInstructionsVersionLine
                config={config}
                skill={resolvedSkill}
                versions={versions}
                selectedFilePath={selectedFile?.path ?? null}
                onSelectVersion={selectVersion}
            />
            {scoutInstructionsFile && !selectedFile && (
                <LemonBanner type="warning">
                    {`v${resolvedSkill.version} has no file named ${scoutInstructionsFile}. Showing SKILL.md instead.`}
                </LemonBanner>
            )}
            {selectedFile ? (
                <ScoutInstructionsFile
                    key={selectedFile.path}
                    skillName={config.skill_name}
                    teamId={teamId}
                    version={resolvedSkill.is_latest ? undefined : resolvedSkill.version}
                    file={selectedFile}
                    files={files}
                    onOpenFile={openFile}
                />
            ) : (
                <ScoutInstructionsDocument
                    files={files}
                    selectedPath={null}
                    onOpenFile={openFile}
                    headings={skillMdHeadings}
                >
                    <LemonMarkdownWithMermaid generateHeadingIds>{resolvedSkill.body}</LemonMarkdownWithMermaid>
                </ScoutInstructionsDocument>
            )}
        </div>
    )
}
