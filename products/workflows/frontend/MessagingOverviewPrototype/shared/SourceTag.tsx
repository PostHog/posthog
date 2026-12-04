// PROTOTYPE (throwaway).
import { LemonTag } from '@posthog/lemon-ui'

import { SOURCE_LABEL, Source } from '../prototypeData'

const SOURCE_TYPE = { workflow: 'primary', broadcast: 'caution', transactional: 'option' } as const

export function SourceTag({ source }: { source: Source }): JSX.Element {
    return (
        <LemonTag type={SOURCE_TYPE[source]} size="small">
            {SOURCE_LABEL[source]}
        </LemonTag>
    )
}
