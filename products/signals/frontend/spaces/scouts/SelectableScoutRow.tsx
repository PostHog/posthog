import { Badge, Card, Checkbox, Text } from '@posthog/quill'

import type { SignalScoutConfigApi, SpaceApi } from 'products/signals/frontend/generated/api.schemas'

import { scoutCadenceLabel } from '../../inbox/utils/scoutGroups'
import { scoutDisplayName } from '../../inbox/utils/scoutRunsWindow'
import { scoutRowStatus } from './spaceScoutsUtils'

export interface SelectableScoutRowProps {
    scout: SignalScoutConfigApi
    currentSpace: SpaceApi | null
    selected: boolean
    disabledReason: string | undefined
    onToggle: (scoutId: string) => void
}

export function SelectableScoutRow({
    scout,
    currentSpace,
    selected,
    disabledReason,
    onToggle,
}: SelectableScoutRowProps): JSX.Element {
    const name = scoutDisplayName(scout)
    const status = scoutRowStatus(scout, undefined, new Date())
    const cadence = scoutCadenceLabel(scout)
    const checkboxId = `signals-space-add-scout-${scout.id}`

    return (
        <Card size="sm" className="p-0">
            <label
                htmlFor={checkboxId}
                className="flex cursor-pointer items-start gap-3 px-3 py-2.5 transition-colors hover:bg-fill-hover"
                data-attr="inbox-space-add-scout-option"
            >
                <span className="pt-0.5">
                    <Checkbox
                        id={checkboxId}
                        checked={selected}
                        disabledReason={disabledReason}
                        onCheckedChange={() => onToggle(scout.id)}
                        data-attr="inbox-space-add-scout-checkbox"
                    />
                </span>
                <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                    <span className="flex min-w-0 flex-wrap items-center gap-2">
                        <Text
                            size="sm"
                            weight="medium"
                            render={<span />}
                            className="min-w-0 truncate text-card-foreground"
                        >
                            {name}
                        </Text>
                        <Badge variant={status.variant}>{status.label}</Badge>
                    </span>
                    <Text size="xs" variant="muted" render={<span />} className="truncate">
                        {currentSpace ? `${cadence} · Currently in ${currentSpace.name}` : cadence}
                    </Text>
                </span>
            </label>
        </Card>
    )
}
