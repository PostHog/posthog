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

import type { WizardRunProjectSelectionApi } from '../../generated/api.schemas'
import {
    wizardExcludedProjects,
    wizardPickableProjects,
    wizardProjectHints,
    wizardProjectPathLabel,
    wizardUnpickableMainApp,
} from '../../lib/wizardProjectSelection'

// The picker shows this many projects at first, in the wizard's order, so the Continue button stays in view.
export const WIZARD_PROJECT_PICKER_VISIBLE_COUNT = 8

export function WizardRunProjectPicker({
    selection,
    choice,
    error,
    submitting,
    onChoose,
    onSubmit,
}: {
    selection: WizardRunProjectSelectionApi
    choice: string | null
    error: string | null
    submitting: boolean
    onChoose: (path: string) => void
    onSubmit: () => void
}): JSX.Element {
    const pickable = wizardPickableProjects(selection)
    const excluded = wizardExcludedProjects(selection)
    const [showAll, setShowAll] = useState(false)
    const first = pickable.slice(0, WIZARD_PROJECT_PICKER_VISIBLE_COUNT)
    const rest = pickable.slice(WIZARD_PROJECT_PICKER_VISIBLE_COUNT)
    // A chosen project stays on screen even when it is past the first rows.
    const shown = showAll ? pickable : [...first, ...rest.filter((project) => project.path === choice)]
    const hiddenCount = pickable.length - shown.length
    const mainApp = wizardUnpickableMainApp(selection)
    // The greyed main app sits after the start folder, so it is in view before any other project.
    const mainAppAt = shown[0]?.is_run_project ? 1 : 0
    const rows = mainApp ? [...shown.slice(0, mainAppAt), mainApp, ...shown.slice(mainAppAt)] : shown

    return (
        <section className="space-y-3" data-attr="wizard-run-project-picker">
            <div>
                <h4 className="m-0">Choose a project</h4>
                <p className="m-0 mt-1 text-sm text-muted">
                    The wizard found more than one project in this repository. Select one
                    {selection.nothing_to_set_up_reason === null && selection.default_project !== null ? (
                        <>
                            {' '}
                            or it will default to{' '}
                            <span className="font-mono">{wizardProjectPathLabel(selection.default_project)}</span>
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
                {rows.map((project, index) => (
                    <Field
                        orientation="horizontal"
                        key={project.path}
                        // A row the program cannot run in reads as disabled at a glance.
                        className={project === mainApp ? 'cursor-not-allowed opacity-40' : undefined}
                        data-attr={project === mainApp ? 'wizard-run-project-picker-unavailable-main-app' : undefined}
                    >
                        <RadioGroupItem
                            value={project.path}
                            id={`wizard-run-project-${index}`}
                            disabled={project === mainApp}
                        />
                        <FieldContent className="flex-row flex-wrap items-baseline gap-x-2 gap-y-0">
                            <FieldLabel htmlFor={`wizard-run-project-${index}`} className="break-all font-mono">
                                {wizardProjectPathLabel(project.path)}
                            </FieldLabel>
                            {wizardProjectHints(project) && (
                                <FieldDescription>{wizardProjectHints(project)}</FieldDescription>
                            )}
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
                        data-attr="wizard-run-project-picker-show-all"
                    >
                        {showAll
                            ? 'Show fewer projects'
                            : `Show ${hiddenCount} more ${hiddenCount === 1 ? 'project' : 'projects'}`}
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
                    disabledReason={choice ? undefined : 'Pick a project first'}
                    data-attr="wizard-run-project-picker-submit"
                >
                    {choice ? `Continue with ${wizardProjectPathLabel(choice)}` : 'Continue'}
                </Button>
            </div>
            {excluded.length > 0 && (
                <Collapsible data-attr="wizard-run-project-picker-excluded">
                    <CollapsibleTrigger className="text-muted">
                        Not available for this program ({excluded.length})
                    </CollapsibleTrigger>
                    <CollapsibleContent>
                        <ul className="m-0 mt-1 list-none space-y-1 p-0 text-xs text-muted">
                            {excluded.map((project) => (
                                <li key={project.path} className="break-all">
                                    <span className="font-mono">{wizardProjectPathLabel(project.path)}</span>
                                    {wizardProjectHints(project) && `: ${wizardProjectHints(project)}`}
                                </li>
                            ))}
                        </ul>
                    </CollapsibleContent>
                </Collapsible>
            )}
        </section>
    )
}
