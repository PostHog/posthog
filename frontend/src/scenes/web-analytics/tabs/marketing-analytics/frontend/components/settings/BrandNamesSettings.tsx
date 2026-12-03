import { useActions, useValues } from 'kea'
import { useEffect, useState } from 'react'

import { IconPlus } from '@posthog/icons'
import { LemonButton, LemonInputSelect } from '@posthog/lemon-ui'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'
import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { teamLogic } from 'scenes/teamLogic'

import type { BrandSuggestionSourceEnumApi } from 'products/marketing_analytics/frontend/generated/api.schemas'

import { marketingAnalyticsSettingsLogic } from '../../logic/marketingAnalyticsSettingsLogic'
import { QuillBrandNamesSettings } from './QuillBrandNamesSettings'

// The backend limits, so a list it rejects is not shown as saved.
const MAX_BRAND_NAMES = 20
const MAX_BRAND_NAME_LENGTH = 80

const BRAND_NAMES_DESCRIPTION =
    'Recommendations count searches with these names as brand searches, matching whole words and ignoring case and accents. Leave empty to use your Search Console domain.'

export interface BrandNameSuggestionOption {
    name: string
    label: string
    origin: BrandSuggestionSourceEnumApi
}

function sameNames(a: string[], b: string[]): boolean {
    return a.length === b.length && a.every((name, index) => name === b[index])
}

function suggestionLabel(name: string, share: number | null): string {
    if (share === null) {
        return name
    }
    const percent = Math.round(share * 100)
    return `${name} · ${percent === 0 ? '<1' : percent}% of search spend`
}

export function BrandNamesSettings(): JSX.Element {
    const { marketingAnalyticsConfig, brandNameSuggestions } = useValues(marketingAnalyticsSettingsLogic)
    const { updateBrandNames, loadBrandNameSuggestions, addBrandNameSuggestion } = useActions(
        marketingAnalyticsSettingsLogic
    )
    const { currentTeamLoading } = useValues(teamLogic)
    const restrictedReason = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })
    const quillSurface = useQuillSurface()

    const saved = marketingAnalyticsConfig?.brand_names ?? []
    // The saved list is a new array on every config change, so the draft resets on its value.
    const savedKey = saved.join('\n')
    const [draft, setDraft] = useState<string[]>(saved)

    useEffect(() => {
        setDraft(savedKey ? savedKey.split('\n') : [])
    }, [savedKey])

    // Suggestions read search term spend, so they load only where this section shows.
    useOnMountEffect(() => {
        if (!restrictedReason) {
            loadBrandNameSuggestions()
        }
    })

    const names = draft.map((name) => name.trim()).filter(Boolean)
    const taken = new Set(names.map((name) => name.toLowerCase()))
    const suggestions: BrandNameSuggestionOption[] = (brandNameSuggestions ?? [])
        .filter((suggestion) => !taken.has(suggestion.name.toLowerCase()))
        .map((suggestion) => ({
            name: suggestion.name,
            label: suggestionLabel(suggestion.name, suggestion.search_spend_share),
            origin: suggestion.origin,
        }))
    const addSuggestion = (suggestion: BrandNameSuggestionOption): void => {
        setDraft([...draft, suggestion.name])
        addBrandNameSuggestion(suggestion.origin)
    }
    const saveDisabledReason =
        restrictedReason ??
        (names.length > MAX_BRAND_NAMES
            ? `Add up to ${MAX_BRAND_NAMES} brand names`
            : names.some((name) => name.length > MAX_BRAND_NAME_LENGTH)
              ? `Brand names can be up to ${MAX_BRAND_NAME_LENGTH} characters`
              : sameNames(names, saved)
                ? 'No changes to save'
                : null)
    // An empty list goes back to the Search Console domain instead of turning brand detection off.
    const save = (): void => updateBrandNames(names.length ? names : null)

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
                suggestions={suggestions}
                onAddSuggestion={addSuggestion}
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
            {suggestions.length > 0 && !restrictedReason && (
                <div className="flex flex-wrap items-center gap-2">
                    <span className="text-muted text-xs">Suggested:</span>
                    {suggestions.map((suggestion) => (
                        <LemonButton
                            key={suggestion.name}
                            size="xsmall"
                            type="secondary"
                            icon={<IconPlus />}
                            onClick={() => addSuggestion(suggestion)}
                            data-attr="marketing-brand-name-suggestion"
                        >
                            {suggestion.label}
                        </LemonButton>
                    ))}
                </div>
            )}
        </div>
    )
}
