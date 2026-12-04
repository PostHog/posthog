import { useState } from 'react'

import {
    Button,
    Collapsible,
    CollapsibleContent,
    CollapsibleTrigger,
    Field,
    FieldContent,
    FieldDescription,
    FieldLabel,
    Item,
    ItemContent,
    ItemDescription,
    RadioGroup,
    RadioGroupItem,
} from '@posthog/quill-primitives'

import { TZLabel } from 'lib/components/TZLabel'

import type { WizardRunAppSelectionApi } from '../../generated/api.schemas'
import {
    wizardExcludedApps,
    wizardPickableApps,
    wizardAppHints,
    wizardAppPathLabel,
    wizardUnpickableMainApp,
} from '../../lib/wizardAppSelection'

// The picker shows this many apps at first, in the wizard's order, so the Continue button stays in view.
export const WIZARD_APP_PICKER_VISIBLE_COUNT = 8

export function WizardRunAppPicker({
    selection,
    choice,
    error,
    submitting,
    onChoose,
    onSubmit,
}: {
    selection: WizardRunAppSelectionApi
    choice: string | null
    error: string | null
    submitting: boolean
    onChoose: (path: string) => void
    onSubmit: () => void
}): JSX.Element {
    const pickable = wizardPickableApps(selection)
    const excluded = wizardExcludedApps(selection)
    const [showAll, setShowAll] = useState(false)
    const first = pickable.slice(0, WIZARD_APP_PICKER_VISIBLE_COUNT)
    const rest = pickable.slice(WIZARD_APP_PICKER_VISIBLE_COUNT)
    // A chosen app stays on screen even when it is past the first rows.
    const shown = showAll ? pickable : [...first, ...rest.filter((app) => app.path === choice)]
    const hiddenCount = pickable.length - shown.length
    const mainApp = wizardUnpickableMainApp(selection)
    // The greyed main app sits after the start folder, so it is in view before any other app.
    const mainAppAt = shown[0]?.is_run_app ? 1 : 0
    const rows = mainApp ? [...shown.slice(0, mainAppAt), mainApp, ...shown.slice(mainAppAt)] : shown

    return (
        <section className="space-y-3" data-attr="wizard-run-app-picker">
            <div>
                <h4 className="m-0">Choose an app</h4>
                <p className="m-0 mt-1 text-sm text-muted">
                    The wizard found more than one app in this repository. Select one
                    {selection.nothing_to_set_up_reason === null && selection.default_app !== null ? (
                        <>
                            {' '}
                            or it will default to{' '}
                            <span className="font-mono">{wizardAppPathLabel(selection.default_app)}</span>
                        </>
                    ) : (
                        ' or the run will end with nothing to set up'
                    )}
                    {selection.expires_at && (
                        <>
                            {' '}
                            <TZLabel time={selection.expires_at} />
                        </>
                    )}
                    .
                </p>
            </div>
            <RadioGroup value={choice ?? ''} onValueChange={(value) => onChoose(String(value))}>
                {rows.map((app, index) => (
                    <Field
                        orientation="horizontal"
                        key={app.path}
                        // A row the program cannot run in reads as disabled at a glance.
                        className={app === mainApp ? 'cursor-not-allowed opacity-40' : undefined}
                        data-attr={app === mainApp ? 'wizard-run-app-picker-unavailable-main-app' : undefined}
                    >
                        <RadioGroupItem value={app.path} id={`wizard-run-app-${index}`} disabled={app === mainApp} />
                        <FieldContent className="flex-row flex-wrap items-baseline gap-x-2 gap-y-0">
                            <FieldLabel htmlFor={`wizard-run-app-${index}`} className="break-all font-mono">
                                {wizardAppPathLabel(app.path)}
                            </FieldLabel>
                            {wizardAppHints(app) && <FieldDescription>{wizardAppHints(app)}</FieldDescription>}
                        </FieldContent>
                    </Field>
                ))}
            </RadioGroup>
            {rest.length > 0 && (
                <div>
                    <Button
                        variant="link"
                        size="sm"
                        onClick={() => setShowAll(!showAll)}
                        data-attr="wizard-run-app-picker-show-all"
                    >
                        {showAll ? 'Show fewer apps' : `Show ${hiddenCount} more ${hiddenCount === 1 ? 'app' : 'apps'}`}
                    </Button>
                </div>
            )}
            {error && (
                <Item tone="destructive" variant="outline">
                    <ItemContent>
                        <ItemDescription>{error}</ItemDescription>
                    </ItemContent>
                </Item>
            )}
            <div>
                <Button
                    variant="primary"
                    onClick={onSubmit}
                    loading={submitting}
                    disabledReason={choice ? undefined : 'Pick an app first'}
                    data-attr="wizard-run-app-picker-submit"
                >
                    {choice ? `Continue with ${wizardAppPathLabel(choice)}` : 'Continue'}
                </Button>
            </div>
            {excluded.length > 0 && (
                <Collapsible data-attr="wizard-run-app-picker-excluded">
                    <CollapsibleTrigger className="text-muted">
                        Not available for this program ({excluded.length})
                    </CollapsibleTrigger>
                    <CollapsibleContent>
                        <ul className="m-0 mt-1 list-none space-y-1 p-0 text-xs text-muted">
                            {excluded.map((app) => (
                                <li key={app.path} className="break-all">
                                    <span className="font-mono">{wizardAppPathLabel(app.path)}</span>
                                    {wizardAppHints(app) && `: ${wizardAppHints(app)}`}
                                </li>
                            ))}
                        </ul>
                    </CollapsibleContent>
                </Collapsible>
            )}
        </section>
    )
}
