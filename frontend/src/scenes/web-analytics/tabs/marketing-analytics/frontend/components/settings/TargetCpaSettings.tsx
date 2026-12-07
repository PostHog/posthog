import { useActions, useValues } from 'kea'
import { useEffect, useState } from 'react'

import { LemonButton, LemonInput } from '@posthog/lemon-ui'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'
import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { teamLogic } from 'scenes/teamLogic'

import { SceneDivider } from '~/layout/scenes/components/SceneDivider'
import { MarketingAnalyticsTargetCpa } from '~/queries/schema/schema-general'

import { marketingAnalyticsSettingsLogic } from '../../logic/marketingAnalyticsSettingsLogic'
import { QuillTargetCpaSettings } from './QuillTargetCpaSettings'

const TARGET_CPA_DESCRIPTION =
    "Recommendations compare campaigns that have no target CPA in Google Ads with the target you set for their ad account, using non-brand cost per conversion. Leave a field empty to compare with the account's own average."

const STALE_TARGET_MESSAGE =
    "Saved for other conversions or another currency, so recommendations don't use it. Enter it again to use it."

export interface TargetCpaRow {
    customerId: string
    title: string
    conversionLabel: string
    draft: string
    stale: boolean
    invalid: boolean
}

function parseTarget(draft: string): number | null | undefined {
    if (!draft.trim()) {
        return null
    }
    const value = Number(draft)
    return Number.isFinite(value) && value > 0 ? value : undefined
}

export function TargetCpaSettings(): JSX.Element | null {
    const { marketingAnalyticsConfig, targetCpaAccounts } = useValues(marketingAnalyticsSettingsLogic)
    const { loadTargetCpaAccounts, updateTargetCpaByAccount } = useActions(marketingAnalyticsSettingsLogic)
    const { currentTeamLoading } = useValues(teamLogic)
    const restrictedReason = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })
    const quillSurface = useQuillSurface()

    useOnMountEffect(() => {
        loadTargetCpaAccounts()
    })

    const saved = marketingAnalyticsConfig?.target_cpa_by_account ?? {}
    const savedKey = JSON.stringify(saved)
    const [drafts, setDrafts] = useState<Record<string, string>>({})
    // Only a target someone edits takes the account's current conversions and currency, so a stale one stays stale.
    const [touched, setTouched] = useState<Set<string>>(new Set())

    // The saved map is a new object on every config change, so the drafts reset on its value.
    useEffect(() => {
        const targets = JSON.parse(savedKey) as Record<string, MarketingAnalyticsTargetCpa>
        setDrafts(
            Object.fromEntries(
                Object.entries(targets).map(([customerId, target]) => [customerId, String(target.value)])
            )
        )
        setTouched(new Set())
    }, [savedKey])

    // An account with no Google Ads customer id has nothing to key a target on, so the section waits for accounts.
    if (!targetCpaAccounts?.length) {
        return null
    }

    const rows: TargetCpaRow[] = targetCpaAccounts.map((account) => {
        const target = saved[account.customer_id]
        const draft = drafts[account.customer_id] ?? ''
        return {
            customerId: account.customer_id,
            title: account.currency ? `${account.name} · ${account.currency}` : account.name,
            conversionLabel: `Counts ${account.conversion_label}`,
            draft,
            stale:
                !!target && (target.conversionUnit !== account.conversion_unit || target.currency !== account.currency),
            invalid: parseTarget(draft) === undefined,
        }
    })

    // Accounts no longer connected keep their targets, so reconnecting one restores it.
    const next: Record<string, MarketingAnalyticsTargetCpa> = { ...saved }
    for (const account of targetCpaAccounts) {
        if (!touched.has(account.customer_id)) {
            continue
        }
        const value = parseTarget(drafts[account.customer_id] ?? '')
        if (value) {
            next[account.customer_id] = {
                value,
                currency: account.currency,
                conversionUnit: account.conversion_unit,
            }
        } else {
            delete next[account.customer_id]
        }
    }
    const saveDisabledReason =
        restrictedReason ??
        (rows.some((row) => row.invalid)
            ? 'Enter a number greater than 0, or leave the field empty'
            : JSON.stringify(next) === savedKey
              ? 'No changes to save'
              : null)
    const save = (): void => updateTargetCpaByAccount(Object.keys(next).length ? next : null)
    const setDraft = (customerId: string, draft: string): void => {
        setDrafts({ ...drafts, [customerId]: draft })
        setTouched(new Set(touched).add(customerId))
    }

    if (quillSurface) {
        return (
            <QuillTargetCpaSettings
                description={TARGET_CPA_DESCRIPTION}
                staleMessage={STALE_TARGET_MESSAGE}
                rows={rows}
                onDraftChange={setDraft}
                onSave={save}
                saving={currentTeamLoading}
                saveDisabledReason={saveDisabledReason}
                restrictedReason={restrictedReason}
            />
        )
    }

    return (
        <div className="flex flex-col gap-4">
            <SceneDivider />
            <div className="space-y-2">
                <h3 className="text-lg font-semibold mb-0 flex items-center gap-2">
                    Target CPA
                    {currentTeamLoading && <Spinner className="text-muted" />}
                </h3>
                <p className="text-muted-foreground text-sm">{TARGET_CPA_DESCRIPTION}</p>
                <div className="max-w-md flex flex-col gap-3">
                    {rows.map((row) => (
                        <div key={row.customerId} className="flex flex-col gap-1">
                            <div className="flex items-center justify-between gap-2">
                                <div className="flex min-w-0 flex-col">
                                    <span className="font-semibold truncate">{row.title}</span>
                                    <span className="text-xs text-muted">{row.conversionLabel}</span>
                                </div>
                                <LemonInput
                                    type="number"
                                    min={0}
                                    value={row.draft === '' ? undefined : Number(row.draft)}
                                    onChange={(value) =>
                                        setDraft(
                                            row.customerId,
                                            value === undefined || Number.isNaN(value) ? '' : String(value)
                                        )
                                    }
                                    placeholder="No target"
                                    className="w-32"
                                    status={row.invalid ? 'danger' : undefined}
                                    disabledReason={restrictedReason}
                                    data-attr="marketing-target-cpa-input"
                                />
                            </div>
                            {row.stale && <span className="text-xs text-warning">{STALE_TARGET_MESSAGE}</span>}
                        </div>
                    ))}
                    <div>
                        <LemonButton
                            type="primary"
                            onClick={save}
                            loading={currentTeamLoading}
                            disabledReason={saveDisabledReason}
                            data-attr="marketing-target-cpa-save"
                        >
                            Save
                        </LemonButton>
                    </div>
                </div>
            </div>
        </div>
    )
}
