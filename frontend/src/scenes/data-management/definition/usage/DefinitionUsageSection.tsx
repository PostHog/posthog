import { ReactNode } from 'react'

import { SceneSection } from '~/layout/scenes/components/SceneSection'

export interface DefinitionUsageSectionProps {
    noun: 'event' | 'property'
    /** The metric cards, laid out in one wrapping row. */
    cards: ReactNode
    /** Content under the cards, such as a table. */
    children?: ReactNode
}

export function DefinitionUsageSection({ noun, cards, children }: DefinitionUsageSectionProps): JSX.Element {
    return (
        <SceneSection
            title="Usage"
            description={`How often this ${noun} was queried in the last 30 days, and which saved insights use it.`}
        >
            <div className="flex flex-wrap gap-2">{cards}</div>
            {children}
        </SceneSection>
    )
}
