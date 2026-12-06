import { Badge } from '@posthog/quill'

import type { SignalSpaceSpecStateEnumApi } from 'products/signals/frontend/generated/api.schemas'

import { SPEC_STATE_BADGE_VARIANT, SPEC_STATE_LABELS } from './specUtils'

export interface SpecStateBadgeProps {
    state: SignalSpaceSpecStateEnumApi
    className?: string
}

export function SpecStateBadge({ state, className }: SpecStateBadgeProps): JSX.Element {
    return (
        <Badge
            variant={SPEC_STATE_BADGE_VARIANT[state]}
            className={className}
            data-attr={`inbox-space-spec-state-${state}`}
        >
            {SPEC_STATE_LABELS[state]}
        </Badge>
    )
}
