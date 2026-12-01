import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { SnippetProps } from './types'

export function FlutterSnippet({ flagKey, variant, onCopy }: SnippetProps): JSX.Element {
    const clientSuffix = 'await Posthog().'
    const flagFunction = 'getFeatureFlag'
    const variantSuffix = ` == '${variant}'`

    return (
        <>
            <CodeSnippet language={Language.Dart} wrap compact onCopy={onCopy}>
                {`if (${clientSuffix}${flagFunction}('${flagKey}')${variantSuffix}) {
  // Do something differently for this user
} else {
  // It's a good idea to let control variant always be the default behaviour,
  // so if something goes wrong with flag evaluation, you don't break your app.
}`}
            </CodeSnippet>
        </>
    )
}
