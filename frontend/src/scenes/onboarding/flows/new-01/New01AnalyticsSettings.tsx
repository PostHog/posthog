import { useActions, useValues } from 'kea'

import { Button, Switch } from '@posthog/quill'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'
import { getMaskingConfigFromLevel, getMaskingLevelFromConfig } from 'scenes/session-recordings/utils'

import { SessionRecordingMaskingLevel } from '~/types'

import { New01Select } from './New01Select'
import { new01SetupLogic } from './new01SetupLogic'

export function New01AnalyticsSettings({ teamId }: { teamId: number }): JSX.Element {
    const { settings, saving, saveError, hasChanges } = useValues(new01SetupLogic({ teamId }))
    const { setDraft, saveSettings } = useActions(new01SetupLogic({ teamId }))
    const restrictedReason = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })
    const disabledReason = saving ? 'Saving settings' : restrictedReason

    return (
        <div className="space-y-4">
            <p className="text-secondary">
                These settings apply to supported SDKs. Changes take effect after you save.
            </p>
            <div className="grid gap-3 sm:grid-cols-2">
                <label className="flex items-center gap-3 rounded-md border border-border bg-card p-3">
                    <Switch
                        aria-label="Autocapture interactions"
                        checked={!settings.autocapture_opt_out}
                        disabledReason={disabledReason}
                        onCheckedChange={(checked) => setDraft({ autocapture_opt_out: !checked })}
                        data-attr="new-01-autocapture"
                    />{' '}
                    <span>
                        <span className="block font-medium">Autocapture interactions</span>
                        <span className="block text-sm text-muted-foreground">
                            Capture clicks and form submissions to see how people use the app.
                        </span>
                    </span>
                </label>
                <label className="flex items-center gap-3 rounded-md border border-border bg-card p-3">
                    <Switch
                        aria-label="Capture heatmaps"
                        checked={!!settings.heatmaps_opt_in}
                        disabledReason={disabledReason}
                        onCheckedChange={(checked) => setDraft({ heatmaps_opt_in: checked })}
                        data-attr="new-01-heatmaps"
                    />{' '}
                    <span>
                        <span className="block font-medium">Capture heatmaps</span>
                        <span className="block text-sm text-muted-foreground">
                            See where visitors click and how far they scroll.
                        </span>
                    </span>
                </label>
                <label className="flex items-center gap-3 rounded-md border border-border bg-card p-3">
                    <Switch
                        aria-label="Capture web vitals"
                        checked={!!settings.autocapture_web_vitals_opt_in}
                        disabledReason={disabledReason}
                        onCheckedChange={(checked) => setDraft({ autocapture_web_vitals_opt_in: checked })}
                        data-attr="new-01-web-vitals"
                    />{' '}
                    <span>
                        <span className="block font-medium">Capture web vitals</span>
                        <span className="block text-sm text-muted-foreground">
                            See whether pages load quickly and respond smoothly.
                        </span>
                    </span>
                </label>
                <label className="flex items-center gap-3 rounded-md border border-border bg-card p-3">
                    <Switch
                        aria-label="Record sessions"
                        checked={!!settings.session_recording_opt_in}
                        disabledReason={disabledReason}
                        onCheckedChange={(checked) => setDraft({ session_recording_opt_in: checked })}
                        data-attr="new-01-session-recording"
                    />{' '}
                    <span>
                        <span className="block font-medium">Record sessions</span>
                        <span className="block text-sm text-muted-foreground">
                            Use Session Replay to see what happened before a user got stuck.
                        </span>
                    </span>
                </label>
            </div>
            <div className="space-y-2">
                <div className="font-semibold">Recording privacy</div>
                <New01Select
                    label="Recording privacy"
                    value={getMaskingLevelFromConfig(settings.session_recording_masking_config ?? {})}
                    disabledReason={disabledReason}
                    dataAttr="new-01-replay-masking"
                    onChange={(level) =>
                        setDraft({
                            session_recording_masking_config: getMaskingConfigFromLevel(
                                level as SessionRecordingMaskingLevel
                            ),
                        })
                    }
                    options={[
                        { value: 'total-privacy', label: 'Mask all text and images' },
                        { value: 'normal', label: 'Mask inputs' },
                        { value: 'free-love', label: 'Mask passwords only' },
                    ]}
                />
                <p className="text-secondary text-xs">
                    Review masking before you enable recordings. Existing custom masking rules stay unchanged unless you
                    choose a new level.
                </p>
            </div>
            {saveError && (
                <p role="alert" className="text-destructive">
                    {saveError}
                </p>
            )}
            <Button
                variant="primary"
                loading={saving}
                disabledReason={restrictedReason || (!hasChanges ? 'No changes to save' : undefined)}
                onClick={saveSettings}
                data-attr="new-01-save-analytics"
            >
                Save changes
            </Button>
        </div>
    )
}
