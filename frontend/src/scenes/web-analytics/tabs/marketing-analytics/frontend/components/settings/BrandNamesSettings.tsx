import { useActions, useValues } from 'kea'
import { useEffect, useState } from 'react'

import { LemonButton, LemonInputSelect } from '@posthog/lemon-ui'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { teamLogic } from 'scenes/teamLogic'

import { marketingAnalyticsSettingsLogic } from '../../logic/marketingAnalyticsSettingsLogic'
import { QuillBrandNamesSettings } from './QuillBrandNamesSettings'

// The backend limits, so a list it rejects is not shown as saved.
const MAX_BRAND_NAMES = 20
const MAX_BRAND_NAME_LENGTH = 80

const BRAND_NAMES_DESCRIPTION =
    'Recommendations count searches with these names as brand searches, matching whole words and ignoring case and accents. Leave empty to use your Search Console domain.'

// Null means the Search Console domain, while an empty list means no brand names at all.
function sameNames(a: string[] | null, b: string[] | null): boolean {
    if (a === null || b === null) {
        return a === b
    }
    return a.length === b.length && a.every((name, index) => name === b[index])
}

export function BrandNamesSettings(): JSX.Element {
    const { savedMarketingAnalyticsConfig } = useValues(marketingAnalyticsSettingsLogic)
    const { updateBrandNames } = useActions(marketingAnalyticsSettingsLogic)
    const { currentTeamLoading } = useValues(teamLogic)
    const restrictedReason = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })
    const quillSurface = useQuillSurface()

    const saved = savedMarketingAnalyticsConfig.brand_names ?? null
    // The saved list is a new array on every config change, so the draft resets on its value.
    const savedKey = (saved ?? []).join('\n')
    const [draft, setDraft] = useState<string[]>(saved ?? [])

    useEffect(() => {
        setDraft(savedKey ? savedKey.split('\n') : [])
    }, [savedKey])

    const names = draft.map((name) => name.trim()).filter(Boolean)
    // An empty list goes back to the Search Console domain instead of turning brand detection off.
    const payload = names.length ? names : null
    const saveDisabledReason =
        restrictedReason ??
        (names.length > MAX_BRAND_NAMES
            ? `Add up to ${MAX_BRAND_NAMES} brand names`
            : names.some((name) => name.length > MAX_BRAND_NAME_LENGTH)
              ? `Brand names can be up to ${MAX_BRAND_NAME_LENGTH} characters`
              : sameNames(payload, saved)
                ? 'No changes to save'
                : null)
    const save = (): void => updateBrandNames(payload)

    if (quillSurface) {
        return (
            <QuillBrandNamesSettings
                description={BRAND_NAMES_DESCRIPTION}
                draft={draft}
                onDraftChange={setDraft}
                onSave={save}
                saving={currentTeamLoading}
                saveDisabledReason={saveDisabledReason}
                restricted={!!restrictedReason}
            />
        )
    }

    return (
        <div className="space-y-2">
            <h3 className="text-lg font-semibold mb-0 flex items-center gap-2">
                Brand names
                {currentTeamLoading && <Spinner className="text-muted" />}
            </h3>
            <p className="text-muted-foreground text-sm">{BRAND_NAMES_DESCRIPTION}</p>
            <div className="max-w-md flex items-start gap-2">
                <LemonInputSelect
                    mode="multiple"
                    allowCustomValues
                    value={draft}
                    onChange={setDraft}
                    options={[]}
                    placeholder="Add a brand name"
                    className="flex-1"
                    disabled={!!restrictedReason}
                    data-attr="marketing-brand-names-input"
                />
                <LemonButton
                    type="primary"
                    onClick={save}
                    loading={currentTeamLoading}
                    disabledReason={saveDisabledReason}
                    data-attr="marketing-brand-names-save"
                >
                    Save
                </LemonButton>
            </div>
        </div>
    )
}
