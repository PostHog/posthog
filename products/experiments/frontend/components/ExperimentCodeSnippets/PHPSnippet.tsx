import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { ServerSideWarning } from './ServerSideWarning'
import { SnippetProps } from './types'

export function PHPSnippet({ flagKey, variant, onCopy }: SnippetProps): JSX.Element {
    return (
        <>
            <CodeSnippet language={Language.PHP} wrap compact onCopy={onCopy}>
                {`if (PostHog::getFeatureFlag('${flagKey}', 'user distinct id') == '${variant}') {
    // Do something differently for this user
} else {
    // It's a good idea to let control variant always be the default behaviour,
    // so if something goes wrong with flag evaluation, you don't break your app.
}`}
            </CodeSnippet>
            <ServerSideWarning />
        </>
    )
}
