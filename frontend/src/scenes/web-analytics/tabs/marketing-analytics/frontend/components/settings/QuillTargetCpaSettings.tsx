import { Button, Heading, Input, Separator, Spinner, Text } from '@posthog/quill'

import type { TargetCpaRow } from './TargetCpaSettings'

export function QuillTargetCpaSettings({
    description,
    staleMessage,
    rows,
    onDraftChange,
    onSave,
    saving,
    saveDisabledReason,
    restrictedReason,
}: {
    description: string
    staleMessage: string
    rows: TargetCpaRow[]
    onDraftChange: (customerId: string, draft: string) => void
    onSave: () => void
    saving: boolean
    saveDisabledReason: string | null
    restrictedReason: string | null
}): JSX.Element {
    return (
        <div className="flex flex-col gap-6">
            <Separator />
            <section className="flex flex-col gap-4">
                <div className="flex flex-col gap-1">
                    <Heading size="sm" render={<h3 className="m-0 flex items-center gap-2" />}>
                        Target CPA
                        {saving && <Spinner />}
                    </Heading>
                    <Text size="xs" variant="muted" render={<p className="m-0" />}>
                        {description}
                    </Text>
                </div>
                <div className="flex max-w-md flex-col gap-3">
                    {rows.map((row) => (
                        <div key={row.customerId} className="flex flex-col gap-1">
                            <div className="flex items-center justify-between gap-2">
                                <div className="flex min-w-0 flex-col">
                                    <Text size="sm" weight="medium" render={<span className="truncate" />}>
                                        {row.title}
                                    </Text>
                                    <Text size="xs" variant="muted" render={<span />}>
                                        {row.conversionLabel}
                                    </Text>
                                </div>
                                <Input
                                    type="number"
                                    min={0}
                                    aria-label={`Target CPA for ${row.title}`}
                                    value={row.draft}
                                    onChange={(event) => onDraftChange(row.customerId, event.target.value)}
                                    placeholder="No target"
                                    className="w-32"
                                    aria-invalid={row.invalid || undefined}
                                    disabledReason={restrictedReason}
                                    data-attr="marketing-target-cpa-input"
                                />
                            </div>
                            {row.stale && (
                                <Text size="xs" className="text-warning-foreground" render={<span />}>
                                    {staleMessage}
                                </Text>
                            )}
                        </div>
                    ))}
                    <div>
                        <Button
                            variant="primary"
                            onClick={onSave}
                            loading={saving}
                            disabledReason={saveDisabledReason}
                            data-attr="marketing-target-cpa-save"
                        >
                            Save
                        </Button>
                    </div>
                </div>
            </section>
        </div>
    )
}
