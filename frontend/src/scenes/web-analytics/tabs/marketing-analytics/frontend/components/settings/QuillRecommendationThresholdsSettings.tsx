import { Button, Field, FieldDescription, FieldError, FieldLabel, Heading, Input, Spinner, Text } from '@posthog/quill'

import type { RecommendationThresholdField } from './RecommendationThresholdsSettings'

export function QuillRecommendationThresholdsSettings({
    currentTeamLoading,
    restrictedReason,
    description,
    fields,
}: {
    currentTeamLoading: boolean
    restrictedReason: string | null
    description: string
    fields: RecommendationThresholdField[]
}): JSX.Element {
    return (
        <section className="flex flex-col gap-4">
            <div className="flex flex-col gap-1">
                <Heading size="sm" render={<h3 className="m-0 flex items-center gap-2" />}>
                    Recommendations
                    {currentTeamLoading && <Spinner />}
                </Heading>
                <Text size="xs" variant="muted" render={<p className="m-0" />}>
                    {description}
                </Text>
            </div>

            {fields.map((field) => (
                <Field key={field.key} data-invalid={field.error ? true : undefined}>
                    <FieldLabel htmlFor={`recommendation-${field.key}`}>{field.label}</FieldLabel>
                    <div className="flex flex-wrap items-center gap-2">
                        <Input
                            id={`recommendation-${field.key}`}
                            type="text"
                            inputMode="numeric"
                            className="w-32"
                            value={field.draft}
                            onChange={(event) => field.onDraftChange(event.target.value)}
                            onKeyDown={(event) => {
                                if (event.key === 'Enter' && !field.saveDisabledReason) {
                                    field.onSave()
                                }
                            }}
                            placeholder={field.placeholder}
                            aria-invalid={field.error ? true : undefined}
                            data-attr={`recommendation-${field.key}-input`}
                            disabledReason={restrictedReason}
                        />
                        <Button
                            variant="primary"
                            onClick={field.onSave}
                            loading={currentTeamLoading}
                            disabledReason={field.saveDisabledReason}
                            data-attr={`recommendation-${field.key}-save-button`}
                        >
                            Save
                        </Button>
                    </div>
                    {field.error ? (
                        <FieldError>{field.error}</FieldError>
                    ) : (
                        <FieldDescription>{field.description}</FieldDescription>
                    )}
                </Field>
            ))}
        </section>
    )
}
