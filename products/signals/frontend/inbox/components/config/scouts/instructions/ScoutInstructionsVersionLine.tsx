import { useActions } from 'kea'
import { combineUrl } from 'kea-router'

import { IconExternal, IconPencil } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonSelect } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { fullNameOrEmail } from 'lib/utils/strings'
import { urls } from 'scenes/urls'

import type { SignalScoutConfigApi as SignalScoutConfig } from 'products/signals/frontend/generated/api.schemas'
import type { LLMSkillApi, LLMSkillVersionSummaryApi } from 'products/skills/frontend/generated/api.schemas'

import { scoutDetailActionsLogic } from '../../../../logics/scoutDetailActionsLogic'

export function ScoutInstructionsVersionLine({
    config,
    skill,
    versions,
    selectedFilePath,
    onSelectVersion,
}: {
    config: SignalScoutConfig
    skill: LLMSkillApi
    versions: LLMSkillVersionSummaryApi[]
    selectedFilePath: string | null
    onSelectVersion: (version: number | null) => void
}): JSX.Element {
    const latestVersion = versions.find((version) => version.is_latest)?.version ?? null
    const versionOptions = (
        versions.some((version) => version.version === skill.version)
            ? versions
            : [{ version: skill.version, is_latest: skill.is_latest }, ...versions]
    ).map((version) => ({
        value: version.version,
        label: version.is_latest ? `v${version.version} (latest)` : `v${version.version}`,
    }))
    const storeUrl = urls.skill(skill.name, {
        file: selectedFilePath ?? undefined,
        version: skill.is_latest ? undefined : skill.version,
    })
    // A canonical scout's skill is re-synced from PostHog's copy, which would overwrite an edit, so only custom scouts offer Edit.
    const canEdit = config.scout_origin === 'custom'

    const { skillOpened } = useActions(scoutDetailActionsLogic({ skillName: config.skill_name }))

    return (
        <div className="flex flex-col gap-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-sm">
                    <LemonSelect
                        size="small"
                        value={skill.version}
                        options={versionOptions}
                        onChange={(version) => onSelectVersion(version === latestVersion ? null : version)}
                        data-attr="scout-instructions-version"
                    />
                    <span className="inline-flex min-w-0 flex-wrap items-baseline gap-x-1 text-secondary">
                        <span>{`Published by ${fullNameOrEmail(skill.created_by)}`}</span>
                        <TZLabel time={skill.created_at} />
                    </span>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    {canEdit && (
                        // Captured on the way down: the link swallows Cmd/Ctrl-clicks before its onClick runs,
                        // and those opens count too.
                        <span className="contents" onClickCapture={() => skillOpened('edit')}>
                            <LemonButton
                                type="secondary"
                                size="small"
                                icon={<IconPencil />}
                                to={combineUrl(urls.skill(skill.name), { edit: true }).url}
                                data-attr="scout-instructions-edit"
                            >
                                Edit
                            </LemonButton>
                        </span>
                    )}
                    <span className="contents" onClickCapture={() => skillOpened('view')}>
                        <LemonButton
                            type="secondary"
                            size="small"
                            icon={<IconExternal />}
                            to={storeUrl}
                            data-attr="scout-instructions-open-in-skill-store"
                        >
                            Open in skill store
                        </LemonButton>
                    </span>
                </div>
            </div>
            {config.run_billing === 'included' && (
                <LemonBanner type="info">
                    PostHog runs this scout at no charge. If you edit it in the skill store, its runs are charged like a
                    custom scout's.
                </LemonBanner>
            )}
            {skill.version_description ? (
                <p className="m-0 text-sm text-secondary italic">{skill.version_description}</p>
            ) : null}
            {!skill.is_latest && (
                <LemonBanner
                    type="info"
                    action={{
                        children: 'Read the latest version',
                        onClick: () => onSelectVersion(null),
                        'data-attr': 'scout-instructions-read-latest',
                    }}
                >
                    {latestVersion !== null
                        ? `You are reading v${skill.version}. The latest version is v${latestVersion}.`
                        : `You are reading v${skill.version}, which is not the latest version.`}
                </LemonBanner>
            )}
        </div>
    )
}
