import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { ServerSideWarning } from './ServerSideWarning'
import { SnippetProps } from './types'

export function RubySnippet({ flagKey, variant, onCopy }: SnippetProps): JSX.Element {
    return (
        <>
            <CodeSnippet language={Language.Ruby} wrap compact onCopy={onCopy}>
                {`experimentFlagValue = posthog.get_feature_flag('${flagKey}', 'user distinct id')

if experimentFlagValue == '${variant}'
    # Do something differently for this user
else
    # It's a good idea to let control variant always be the default behaviour,
    # so if something goes wrong with flag evaluation, you don't break your app.
end`}
            </CodeSnippet>
            <ServerSideWarning />
        </>
    )
}
