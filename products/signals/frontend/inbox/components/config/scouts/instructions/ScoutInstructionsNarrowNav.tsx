import clsx from 'clsx'

import { IconChevronDown } from '@posthog/icons'
import { LemonButton, LemonMenu, LemonSelect } from '@posthog/lemon-ui'

import type { LLMSkillFileManifestApi } from 'products/skills/frontend/generated/api.schemas'

import { InstructionsHeading } from './scoutInstructionsOutline'

// A bundled file always has a path, so the empty string is free to stand for SKILL.md in the select.
const SKILL_MD_VALUE = ''

/** The narrow-pane stand-in for the rail: above the reader, the files are a select and the contents a menu. */
export function ScoutInstructionsNarrowNav({
    files,
    selectedPath,
    onOpenFile,
    headings,
    onSelectHeading,
    className,
}: {
    files: LLMSkillFileManifestApi[]
    selectedPath: string | null
    onOpenFile: (path: string | null) => void
    headings: InstructionsHeading[]
    onSelectHeading: (slug: string) => void
    className?: string
}): JSX.Element {
    return (
        <div className={clsx('flex flex-col gap-2', className)}>
            <LemonSelect
                size="small"
                fullWidth
                value={selectedPath ?? SKILL_MD_VALUE}
                onChange={(value) => onOpenFile(value === SKILL_MD_VALUE ? null : value)}
                options={[
                    { value: SKILL_MD_VALUE, label: 'SKILL.md' },
                    ...files.map((file) => ({ value: file.path, label: file.path })),
                ]}
                data-attr="scout-instructions-file-select"
            />
            <LemonMenu
                items={headings.map((heading, index) => ({
                    key: `${index}-${heading.slug}`,
                    label: heading.label,
                    onClick: () => onSelectHeading(heading.slug),
                }))}
            >
                <LemonButton
                    size="small"
                    type="secondary"
                    sideIcon={<IconChevronDown />}
                    disabledReason={headings.length === 0 ? 'No headings in this file' : undefined}
                    className="self-start"
                    data-attr="scout-instructions-contents-menu"
                >
                    Contents
                </LemonButton>
            </LemonMenu>
        </div>
    )
}
