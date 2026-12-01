import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { SnippetProps } from './types'

export function RNSnippet({ flagKey, variant, onCopy }: SnippetProps): JSX.Element {
    return (
        <>
            <CodeSnippet language={Language.JavaScript} wrap compact onCopy={onCopy}>
                {`if (posthog.getFeatureFlag('${flagKey}') === '${variant}') {
    // Do something differently for this user
} else {
    // It's a good idea to let control variant always be the default behaviour,
    // so if something goes wrong with flag evaluation, you don't break your app.
}`}
            </CodeSnippet>
        </>
    )
}
