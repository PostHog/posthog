import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { ServerSideWarning } from './ServerSideWarning'
import { SnippetProps } from './types'

export function NodeJSSnippet({ flagKey, variant, onCopy }: SnippetProps): JSX.Element {
    return (
        <>
            <CodeSnippet language={Language.JavaScript} wrap compact onCopy={onCopy}>
                {`const experimentFlagValue = await client.getFeatureFlag('${flagKey}', 'user distinct id')

if (experimentFlagValue === '${variant}') {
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
