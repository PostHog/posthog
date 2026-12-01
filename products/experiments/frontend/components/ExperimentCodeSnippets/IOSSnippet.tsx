import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { SnippetProps } from './types'

export function IOSSnippet({ flagKey, variant, onCopy }: SnippetProps): JSX.Element {
    return (
        <>
            <CodeSnippet language={Language.Swift} wrap compact onCopy={onCopy}>
                {`if (PostHogSDK.shared.getFeatureFlag("${flagKey}") as? String == "${variant}") {
    // do something
} else {
    // It's a good idea to let control variant always be the default behaviour,
    // so if something goes wrong with flag evaluation, you don't break your app.
}`}
            </CodeSnippet>
        </>
    )
}
