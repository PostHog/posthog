import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { SnippetProps } from './types'

export function JSSnippet({ flagKey, variant, onCopy, onTestCopy }: SnippetProps): JSX.Element {
    return (
        <div>
            <CodeSnippet language={Language.JavaScript} wrap compact onCopy={onCopy}>
                {`if (posthog.getFeatureFlag('${flagKey}') === '${variant}') {
    // Do something differently for this user
} else {
    // It's a good idea to let control variant always be the default behaviour,
    // so if something goes wrong with flag evaluation, you don't break your app.
}`}
            </CodeSnippet>
            <h3 className="text-sm font-medium mt-4 mb-1">Test that it works</h3>
            <CodeSnippet language={Language.JavaScript} wrap compact onCopy={onTestCopy}>
                {`posthog.featureFlags.overrideFeatureFlags({ flags: {'${flagKey}': '${variant}'} })`}
            </CodeSnippet>
        </div>
    )
}
