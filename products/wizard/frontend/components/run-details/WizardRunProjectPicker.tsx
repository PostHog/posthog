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
} from '../../lib/wizardProjectSelection'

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
                {pickable.map((project, index) => (
                    <Field orientation="horizontal" key={project.path}>
                        <RadioGroupItem value={project.path} id={`wizard-run-project-${index}`} />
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
            {error && (
                <Item tone="destructive" variant="outline">
                    <ItemContent>
                        <ItemDescription>{error}</ItemDescription>
                    </ItemContent>
                </Item>
            )}
            <Button
                variant="primary"
                onClick={onSubmit}
                loading={submitting}
                disabledReason={choice ? undefined : 'Pick a project first'}
                data-attr="wizard-run-project-picker-submit"
            >
                {choice ? `Continue with ${wizardProjectPathLabel(choice)}` : 'Continue'}
            </Button>
        </section>
    )
}
