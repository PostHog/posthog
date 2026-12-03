import { LemonButton } from '@posthog/lemon-ui'

import { HomeSectionMessage } from './HomeSectionMessage'

export interface HomeSectionRetryProps {
    text: string
    onRetry: () => void
    'data-attr': string
}

export function HomeSectionRetry({ text, onRetry, 'data-attr': dataAttr }: HomeSectionRetryProps): JSX.Element {
    return (
        <HomeSectionMessage text={text}>
            <LemonButton size="xsmall" type="secondary" onClick={onRetry} data-attr={dataAttr}>
                Retry
            </LemonButton>
        </HomeSectionMessage>
    )
}
