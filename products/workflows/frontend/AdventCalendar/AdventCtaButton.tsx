import { LemonButton } from '@posthog/lemon-ui'

import { ADVENT_CTA_PINNED_VARIANTS, reportAdventCtaClicked } from './adventCta'
import { useAdventCtaVariant } from './useAdventCtaVariant'

export function AdventCtaButton(): JSX.Element {
    const variant = useAdventCtaVariant()
    const { label, to } = ADVENT_CTA_PINNED_VARIANTS[variant]

    return (
        <LemonButton type="primary" data-attr="advent-cta" to={to()} onClick={() => reportAdventCtaClicked(variant)}>
            {label}
        </LemonButton>
    )
}
