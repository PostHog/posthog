import { Button, Heading, Spinner, Text } from '@posthog/quill'

import { QuillPropertyValueSelect } from 'lib/components/PropertyFilters/components/QuillPropertyValueSelect'

export function QuillBrandNamesSettings({
    description,
    draft,
    onDraftChange,
    onSave,
    saving,
    saveDisabledReason,
    restricted,
}: {
    description: string
    draft: string[]
    onDraftChange: (names: string[]) => void
    onSave: () => void
    saving: boolean
    saveDisabledReason: string | null
    restricted: boolean
}): JSX.Element {
    return (
        <section className="flex flex-col gap-4">
            <div className="flex flex-col gap-1">
                <Heading size="sm" render={<h3 className="m-0 flex items-center gap-2" />}>
                    Brand names
                    {saving && <Spinner />}
                </Heading>
                <Text size="xs" variant="muted" render={<p className="m-0" />}>
                    {description}
                </Text>
            </div>
            <div className="flex flex-wrap items-start gap-2">
                <fieldset disabled={restricted} className="contents">
                    <QuillPropertyValueSelect
                        values={draft}
                        options={[]}
                        multiple
                        allowCustomValues
                        loading={false}
                        onChange={onDraftChange}
                        onInputChange={() => {}}
                        splitOnComma
                        placeholder="Add a brand name"
                        invalid={false}
                        className="min-w-60 max-w-md flex-1"
                    />
                </fieldset>
                <Button
                    variant="primary"
                    onClick={onSave}
                    loading={saving}
                    disabledReason={saveDisabledReason}
                    data-attr="marketing-brand-names-save"
                >
                    Save
                </Button>
            </div>
        </section>
    )
}
